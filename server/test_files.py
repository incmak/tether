"""Files explorer (files.py) against a temporary root. No network, no tmux."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import ctypes
import errno
import io
import json
import os
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from urllib.parse import quote

import file_thumbs
import files
import prefs_sync


UNSUPPORTED_RENAME_MESSAGE = (
    'This disk cannot rename items without a risk of replacing another item, so Tether changed nothing. '
    'Some network and FUSE disks, such as sshfs, work this way.'
)


class FakeHandler:
    def __init__(self, path='/', headers=None, body=b''):
        self.path = path
        self.headers = headers or {}
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.close_connection = False
        self.status = None
        self.sent = {}
        self.answer = None

    def respond(self, status, body, content_type='application/json', cache='no-store'):
        self.status, self.answer = status, body

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.sent[key] = value

    def end_headers(self):
        pass


def webp(width, height):
    """The header of a WebP picture: enough for the size check."""
    return b'RIFF\0\0\0\0WEBPVP8X' + bytes(8) + (width - 1).to_bytes(3, 'little') + (height - 1).to_bytes(3, 'little')


class Reader:
    """A request body that records how much each read asked for."""

    def __init__(self, size, stop_at=None):
        self.left, self.reads, self.stop_at, self.given = size, [], stop_at, 0

    def read(self, count):
        self.reads.append(count)
        if self.stop_at is not None and self.given >= self.stop_at:
            return b''
        count = min(count, self.left, self.stop_at - self.given if self.stop_at is not None else count)
        self.left -= count
        self.given += count
        return b'x' * count


class FilesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name).resolve()
        self.root = base / 'home'
        self.outside = base / 'elsewhere'
        self.root.mkdir()
        self.outside.mkdir()
        (self.outside / 'loot.txt').write_text('outside')
        (self.root / 'proj').mkdir()
        (self.root / 'proj' / 'app.py').write_text('print(1)\n')
        (self.root / 'proj' / '.env').write_text('KEY=1\n')
        (self.root / 'proj' / 'api_token.txt').write_text('t')
        (self.root / 'proj' / 'sub').mkdir()
        (self.root / 'proj' / 'sub' / 'id_rsa').write_text('k')
        (self.root / 'proj' / 'sub' / 'notes.md').write_text('# hi\n')
        (self.root / '.ssh').mkdir()
        (self.root / '.ssh' / 'config').write_text('Host x\n')
        (self.root / '.bashrc').write_text('alias x=y\n')
        (self.root / 'escape').symlink_to(self.outside)
        (self.root / 'proj-link').symlink_to(self.root / 'proj')
        (self.root / 'ssh-link').symlink_to(self.root / '.ssh')
        self.now = 1_000_000.0
        patches = [mock.patch.object(files, 'clock', lambda: self.now),
                   mock.patch.object(prefs_sync, 'FILE', base / 'prefs.json'),
                   mock.patch.object(file_thumbs.paths, 'FILE_THUMBS', base / 'thumbs'),
                   mock.patch.dict(os.environ, {'MOBILE_TMUX_FILES_ROOT': str(self.root)})]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        files.set_secrets(False)

    def tearDown(self):
        files.set_secrets(False)
        self.temp.cleanup()

    def assertCode(self, code, call, *args):
        with self.assertRaises(files.FilesError) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception

    def names(self, path='~', hidden=True):
        return [entry['name'] for entry in files.list_folder(path, hidden=hidden)['entries']]

    # ---- root ----

    def test_root_escape_with_dotdot(self):
        self.assertCode('outside', files.list_folder, '~/..')
        self.assertCode('outside', files.list_folder, '~/proj/../../elsewhere')
        self.assertCode('outside', files.stat_path, str(self.outside / 'loot.txt'))
        self.assertCode('outside', files.make_folder, '~/..', 'x')
        self.assertCode('outside', files.upload, Reader(1), 1, '~/../elsewhere', 'a.txt')
        self.assertFalse((self.outside / 'x').exists())

    def test_root_escape_with_symlink(self):
        self.assertNotIn('escape', self.names())  # links that leave the root are left out
        self.assertIn('proj-link', self.names())
        self.assertCode('outside', files.list_folder, '~/escape')
        self.assertCode('outside', files.preview, '~/escape/loot.txt')
        self.assertCode('outside', files.send_raw, FakeHandler(), '~/escape/loot.txt', True, self.root)
        self.assertCode('outside', files.upload, Reader(1), 1, '~/escape', 'a.txt')
        self.assertCode('outside', files.transfer, ['~/proj/app.py'], '~/escape', False)
        self.assertCode('outside', files.size_of, ['~/escape'])
        self.assertEqual(sorted(os.listdir(self.outside)), ['loot.txt'])

    def test_writes_refuse_a_symlink_as_the_item(self):
        self.assertCode('link', files.rename, '~/proj-link', 'other')
        self.assertCode('link', files.delete, ['~/proj-link'])
        self.assertCode('link', files.transfer, ['~/proj-link'], '~/proj/sub', True)
        self.assertTrue((self.root / 'proj-link').is_symlink())

    def test_open_dir_does_not_follow_a_swapped_symlink(self):
        # A folder swapped for a symlink after the root check: the component-by-component open refuses it.
        self.assertCode('changed', files.open_dir, self.root, self.root / 'proj-link')
        self.assertCode('changed', files.open_dir, self.root, self.root / 'escape')

    def test_paths_come_back_in_home_style(self):
        listing = files.list_folder('~/proj')
        self.assertEqual((listing['path'], listing['parent']), ('~/proj', '~'))
        self.assertEqual(files.list_folder('~')['parent'], None)
        self.assertEqual(files.list_folder(str(self.root / 'proj'))['path'], '~/proj')
        self.assertIn('~/proj/app.py', [entry['path'] for entry in listing['entries']])

    # ---- secrets ----

    def test_secrets_hidden_by_default_even_with_hidden_on(self):
        self.assertNotIn('.ssh', self.names('~', hidden=True))
        self.assertNotIn('ssh-link', self.names('~', hidden=True))
        self.assertIn('.bashrc', self.names('~', hidden=True))
        self.assertNotIn('.bashrc', self.names('~', hidden=False))
        self.assertEqual(sorted(self.names('~/proj', hidden=True)), ['app.py', 'sub'])
        self.assertNotIn('id_rsa', self.names('~/proj/sub'))
        for call in (files.list_folder, files.stat_path, files.preview):
            self.assertCode('secret', call, '~/.ssh/config' if call is not files.list_folder else '~/.ssh')
        self.assertCode('secret', files.preview, '~/proj/.env')
        self.assertCode('secret', files.list_folder, '~/ssh-link')
        hits = files.search('~', 'i', hidden=True)['hits']
        self.assertFalse([hit for hit in hits if hit['secret'] or hit['name'] in ('id_rsa', '.env', 'api_token.txt', 'config')])

    def test_secret_window_opens_for_ten_minutes(self):
        state = files.set_secrets(True)
        self.assertEqual(state, {'on': True, 'expires_at': self.now + 600})
        listing = files.list_folder('~', hidden=True)
        self.assertEqual(listing['secrets'], state)
        self.assertEqual(files.search('~', 'config')['secrets'], state)
        ssh = next(entry for entry in listing['entries'] if entry['name'] == '.ssh')
        self.assertTrue(ssh['secret'])
        self.assertIn('.env', self.names('~/proj'))
        self.assertEqual(files.list_folder('~/.ssh')['entries'][0]['name'], 'config')
        self.assertTrue(files.stat_path('~/proj/.env')['secret'])
        self.assertEqual(files.preview('~/proj/.env')['lines'], ['KEY=1'])
        self.assertEqual(files.places()['secrets'], state)
        self.now += 599
        self.assertIn('.env', self.names('~/proj'))
        self.now += 2  # past 10 minutes: the server closes the window by itself
        self.assertNotIn('.env', self.names('~/proj'))
        self.assertCode('secret', files.stat_path, '~/proj/.env')
        self.assertEqual(files.secrets_state(), {'on': False, 'expires_at': None})

    def test_secret_window_can_be_closed(self):
        files.set_secrets(True)
        self.assertEqual(files.set_secrets(False), {'on': False, 'expires_at': None})
        self.assertCode('secret', files.preview, '~/proj/.env')
        self.assertCode('invalid', files.set_secrets, 'yes')

    def test_calls_config_stays_hidden_when_the_secret_window_is_open(self):
        folder = self.root / 'config/calls'
        folder.mkdir(parents=True)
        config = folder / 'briskbot.json'
        config.write_text('{"url":"https://bot.example","token":"dummy-secret"}')
        (self.root / 'alias').symlink_to(folder)
        (self.root / 'config-link.json').symlink_to(config)
        files.set_secrets(True)
        with mock.patch.object(files.paths, 'CALLS_CONFIG', config, create=True):
            for path in ('~/config/calls', '~/config/calls/briskbot.json', '~/alias', '~/alias/briskbot.json',
                         '~/config-link.json'):
                for read in (files.list_folder, files.stat_path, files.preview):
                    with self.subTest(path=path, read=read.__name__):
                        self.assertCode('secret', read, path)
            self.assertNotIn('calls', self.names('~/config', hidden=True))
            self.assertNotIn('config-link.json', self.names('~', hidden=True))
            self.assertNotIn('alias', self.names('~', hidden=True))
            self.assertEqual(files.search('~', 'briskbot', hidden=True)['hits'], [])
            self.assertCode('secret', files.search, '~/alias', 'briskbot')
            self.assertCode('secret', files.send_raw, FakeHandler(), '~/alias/briskbot.json', True, self.root)
            self.assertCode('secret', files.zip_tops, ['~/alias'], self.root)
            self.assertEqual(files.size_of(['~/config'])['files'], 0)
            self.assertCode('secret', files.make_folder, '~/alias', 'new')
            self.assertCode('secret', files.rename, '~/config/calls/briskbot.json', 'new.json')
            self.assertCode('secret', files.rename, '~/config-link.json', 'new.json')
            self.assertCode('secret', files.rename, '~/config', 'new')
            self.assertCode('secret', files.duplicate, '~/config')

    def test_kept_thumbs_stay_hidden_after_their_picture_becomes_secret(self):
        folder = self.root / '.cache/tether/thumbs'
        (self.root / 'proj' / 'shot.png').write_bytes(b'one')
        with mock.patch.object(file_thumbs.paths, 'FILE_THUMBS', folder), \
                mock.patch.object(file_thumbs.image_shrink, 'thumbnail', side_effect=lambda data, side: webp(side, 1)):
            self.assertEqual(self.thumb('~/proj/shot.png').status, 200)
            name = next(item.name for item in folder.iterdir() if item.name != file_thumbs.MARK)
            (self.root / 'proj' / 'shot.png').rename(self.root / 'proj' / 'secret-shot.png')
            (self.root / 'alias').symlink_to(folder)
            self.assertEqual(self.thumb('~/proj/secret-shot.png').answer['code'], 'secret')
            for window in (False, True):
                files.set_secrets(window)
                for path in ('~/.cache/tether/thumbs/' + name, '~/alias/' + name):
                    with self.subTest(path=path, window=window):
                        for read in (files.stat_path, files.preview):
                            self.assertCode('secret', read, path)
                        self.assertCode('secret', files.send_raw, FakeHandler(), path, True, self.root)
                        self.assertCode('secret', files.zip_tops, [path], self.root)
                        self.assertCode('secret', files.duplicate, path)
                        self.assertEqual(self.thumb(path).answer['code'], 'secret')
                        with self.assertRaises(ValueError):
                            files.media_files.resolve(path.replace('~', str(self.root)), None, self.root)
                self.assertCode('secret', files.list_folder, '~/alias')
                self.assertNotIn('thumbs', self.names('~/.cache/tether', hidden=True))
                self.assertEqual(files.search('~', name[:12], hidden=True)['hits'], [])
                self.assertEqual(files.size_of(['~/.cache'])['files'], 0)
                # A move of a parent would take the copies out of the closed folder.
                self.assertCode('secret', files.rename, '~/.cache/tether', 'open')
                self.assertCode('secret', files.transfer, ['~/.cache/tether'], '~/proj', True)

    def test_secret_paths_stay_blocked_for_raw_zip_and_writes_inside_the_window(self):
        files.set_secrets(True)
        handler = FakeHandler()
        self.assertCode('secret', files.send_raw, handler, '~/proj/.env', True, self.root)
        self.assertCode('secret', files.send_raw, handler, '~/.ssh/config', False, self.root)
        self.assertIsNone(handler.status)
        self.assertCode('secret', files.size_of, ['~/proj/.env'])
        self.assertCode('secret', files.zip_tops, ['~/.ssh'], self.root)
        self.assertEqual(files.preview('~/proj/sub/id_rsa')['kind'], 'text')  # read is fine in the window
        (self.root / '.ssh' / 'shot.png').write_bytes(b'\x89PNG')
        self.assertEqual(files.preview('~/.ssh/shot.png')['reason'], 'secret')  # no raw URL for secret media
        writes = [
            (files.upload, Reader(3), 3, '~/.ssh', 'a.txt'),
            (files.upload, Reader(3), 3, '~/proj', '.env.local'),
            (files.upload, Reader(3), 3, '~/proj', 'my-secret.txt'),
            (files.make_folder, '~/.ssh', 'new'),
            (files.make_folder, '~/proj', '.ssh'),
            (files.rename, '~/proj/.env', 'env.txt'),
            (files.rename, '~/proj/app.py', '.env'),
            (files.rename, '~/.ssh', 'ssh'),
            (files.duplicate, '~/proj/.env'),
            (files.transfer, ['~/proj/.env'], '~/proj/sub', False),
            (files.transfer, ['~/proj/app.py'], '~/.ssh', False),
            (files.transfer, ['~/.ssh/config'], '~/proj', True),
            (files.transfer, ['~/proj/app.py'], '~/.ssh', True),
            (files.delete, ['~/proj/.env']),
            (files.delete, ['~/.ssh']),
        ]
        for call, *args in writes:
            with self.subTest(call=call.__name__, args=args[-2:]):
                self.assertCode('secret', call, *args)
        self.assertEqual(sorted(os.listdir(self.root / '.ssh')), ['config', 'shot.png'])
        self.assertEqual(sorted(os.listdir(self.root / 'proj')), ['.env', 'api_token.txt', 'app.py', 'sub'])
        self.assertFalse((self.root / '.local').exists())

    def test_zip_and_size_skip_secrets_inside_a_folder(self):
        files.set_secrets(True)  # the window does not let secrets into a zip
        size = files.size_of(['~/proj'])
        self.assertEqual(size['skipped']['secret'], 3)  # .env, api_token.txt, sub/id_rsa
        self.assertEqual((size['files'], size['folders']), (2, 2))
        self.assertEqual(size['bytes'], len('print(1)\n') + len('# hi\n'))
        self.assertIn('3 secret items will be left out.', size['note'])
        out = io.BytesIO()
        files.write_zip(files._Counting(out), files.zip_tops(['~/proj'], self.root), self.root)
        with zipfile.ZipFile(io.BytesIO(out.getvalue())) as archive:
            self.assertEqual(sorted(archive.namelist()), ['proj/', 'proj/app.py', 'proj/sub/', 'proj/sub/notes.md'])
            self.assertEqual(archive.read('proj/sub/notes.md'), b'# hi\n')

    def test_zip_streams_to_a_socket_without_seek_and_skips_links(self):
        (self.root / 'proj' / 'out-link').symlink_to(self.outside / 'loot.txt')
        (self.root / 'a.txt').write_text('A')

        class Socketish:
            def __init__(self):
                self.data = bytearray()

            def write(self, data):
                self.data += data
                return len(data)

            def flush(self):
                pass

        handler = FakeHandler('/mobile/api/files/zip?path=~/proj&path=~/a.txt')
        handler.wfile = Socketish()
        files.serve_get(handler, '/mobile/api/files/zip')
        self.assertEqual(handler.status, 200)
        self.assertIn('files.zip', handler.sent['Content-Disposition'])
        with zipfile.ZipFile(io.BytesIO(bytes(handler.wfile.data))) as archive:
            names = archive.namelist()
        self.assertIn('a.txt', names)
        self.assertFalse([name for name in names if 'loot' in name or 'out-link' in name])
        self.assertEqual(files.size_of(['~/proj'])['skipped']['links'], 1)

    # ---- names ----

    def test_clash_names(self):
        for _ in range(3):
            files.upload(Reader(2), 2, '~/proj', 'report.pdf')
        self.assertTrue({'report.pdf', 'report (2).pdf', 'report (3).pdf'} <= set(os.listdir(self.root / 'proj')))
        self.assertEqual(files.duplicate('~/proj/report (2).pdf')['name'], 'report (4).pdf')
        self.assertEqual(files.make_folder('~/proj', 'sub')['name'], 'sub (2)')
        (self.root / 'dest').mkdir()
        (self.root / 'dest' / 'app.py').write_text('old')
        copied = files.transfer(['~/proj/app.py'], '~/dest', False)
        self.assertEqual(copied['done'], [{'from': '~/proj/app.py', 'path': '~/dest/app (2).py'}])
        moved = files.transfer(['~/proj/app.py'], '~/dest', True)
        self.assertEqual(moved['done'][0]['path'], '~/dest/app (3).py')
        self.assertEqual((self.root / 'dest' / 'app.py').read_text(), 'old')
        self.assertFalse((self.root / 'proj' / 'app.py').exists())
        self.assertEqual(list(files.numbered('.bashrc', False))[1], '.bashrc (2)')

    def test_rename_does_not_overwrite(self):
        (self.root / 'proj' / 'b.py').write_text('b')
        self.assertCode('exists', files.rename, '~/proj/app.py', 'b.py')
        self.assertEqual(files.rename('~/proj/app.py', 'c.py')['path'], '~/proj/c.py')
        self.assertCode('invalid', files.rename, '~/proj/c.py', 'a/b')
        self.assertCode('invalid', files.rename, '~/proj/c.py', '..')
        self.assertCode('invalid', files.rename, '~', 'x')

    def test_rename_rejects_a_late_destination(self):
        source = self.root / 'proj' / 'app.py'
        target = source.with_name('édit.py')
        publish = files.rename_noreplace

        def compete(old, new, **folders):
            self.assertEqual(new, target.name)
            with target.open('xb') as other:
                other.write(b'other writer')
            return publish(old, new, **folders)

        body = json.dumps({'path': '~/proj/app.py', 'name': target.name}).encode()
        handler = FakeHandler(headers={'Content-Length': str(len(body))}, body=body)
        with mock.patch.object(files, 'rename_noreplace', side_effect=compete):
            files.serve_post(handler, '/mobile/api/files/rename')
        self.assertEqual((handler.status, handler.answer['code']), (409, 'exists'))
        self.assertEqual(source.read_bytes(), b'print(1)\n')
        self.assertEqual(target.read_bytes(), b'other writer')

    def test_move_retries_late_regular_and_numbered_destinations(self):
        target = self.root / 'dest'
        target.mkdir()
        publish = files.rename_noreplace
        source = self.root / 'proj' / 'app.py'
        payload = source.read_bytes()

        def compete(old, new, **folders):
            if new in ('app.py', 'app (2).py'):
                with (target / new).open('xb') as other:
                    other.write(new.encode())
            return publish(old, new, **folders)

        with mock.patch.object(files, 'rename_noreplace', side_effect=compete):
            result = files.transfer(['~/proj/app.py'], '~/dest', True)
        self.assertEqual(result, {'done': [{'from': '~/proj/app.py', 'path': '~/dest/app (3).py'}], 'failed': []})
        self.assertEqual((target / 'app.py').read_bytes(), b'app.py')
        self.assertEqual((target / 'app (2).py').read_bytes(), b'app (2).py')
        self.assertEqual((target / 'app (3).py').read_bytes(), payload)
        self.assertFalse(source.exists())

    def test_move_retries_a_late_empty_directory(self):
        target = self.root / 'dest'
        target.mkdir()
        incumbent = target / 'sub'
        publish = files.rename_noreplace
        created = []

        def compete(old, new, **folders):
            if new == 'sub':
                incumbent.mkdir()
                created.append(incumbent.stat().st_ino)
            return publish(old, new, **folders)

        with mock.patch.object(files, 'rename_noreplace', side_effect=compete):
            result = files.transfer(['~/proj/sub'], '~/dest', True)
        self.assertEqual(result['done'], [{'from': '~/proj/sub', 'path': '~/dest/sub (2)'}])
        self.assertEqual(result['failed'], [])
        self.assertEqual(incumbent.stat().st_ino, created[0])
        self.assertEqual(list(incumbent.iterdir()), [])
        self.assertEqual((target / 'sub (2)' / 'notes.md').read_bytes(), b'# hi\n')

    def test_copy_and_duplicate_retry_collision_with_complete_staged_bytes(self):
        target = self.root / 'dest'
        target.mkdir()
        source = self.root / 'proj' / 'app.py'
        publish = files.rename_noreplace
        payload = source.read_bytes()
        for action, destination, candidate in (('copy', target, 'app.py'), ('duplicate', source.parent, 'app (2).py')):
            with self.subTest(action=action):
                attempts = []

                def compete(old, new, **folders):
                    fd = os.open(old, files.READ_FLAGS, dir_fd=folders['src_dir_fd'])
                    with os.fdopen(fd, 'rb') as staged:
                        self.assertEqual(staged.read(), payload)
                        attempts.append(os.fstat(staged.fileno()).st_ino)
                    if new == candidate:
                        with (destination / new).open('xb') as other:
                            other.write(b'other writer')
                    return publish(old, new, **folders)

                with mock.patch.object(files, 'rename_noreplace', side_effect=compete):
                    if action == 'copy':
                        result = files.transfer(['~/proj/app.py'], '~/dest', False)
                        self.assertEqual(result['failed'], [])
                        final = 'app (2).py'
                        self.assertEqual(result['done'][0]['path'], '~/dest/' + final)
                    else:
                        final = 'app (3).py'
                        self.assertEqual(files.duplicate('~/proj/app.py')['name'], final)
                self.assertGreaterEqual(len(attempts), 2)
                self.assertEqual(len(set(attempts)), 1)
                self.assertEqual((destination / candidate).read_bytes(), b'other writer')
                self.assertEqual((destination / final).read_bytes(), payload)
                self.assertEqual(source.read_bytes(), payload)
                self.assertFalse(any(p.name.startswith('.tether-copy-') for p in destination.iterdir()))

    def test_copy_refuses_when_a_reader_locks_the_new_lease_first(self):
        """A reader of the folder (a sandboxed agent) can lock the lease between its create and our lock (B605)."""
        import fcntl
        target = self.root / 'dest'
        target.mkdir()
        project = self.root / 'proj'
        real = os.open
        held = []

        def observer_wins(name, flags, mode=0o777, *, dir_fd=None):
            fd = real(name, flags, mode, dir_fd=dir_fd)
            if isinstance(name, str) and name.endswith(files.COPY_LEASE_SUFFIX) and flags & os.O_EXCL:
                reader = real(name, os.O_RDONLY, dir_fd=dir_fd)
                fcntl.flock(reader, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(reader)
            return fd
        try:
            for action in ('copy', 'duplicate'):
                with self.subTest(action):
                    folder = target if action == 'copy' else project
                    before = set(folder.iterdir())
                    with mock.patch.object(files.os, 'open', side_effect=observer_wins):
                        if action == 'copy':
                            result = files.transfer(['~/proj/app.py'], '~/dest', False)
                            self.assertEqual(result['done'], [])
                            self.assertEqual(result['failed'], [{'path': '~/proj/app.py',
                                                                 'error': 'Another program held the copy. Try again.'}])
                        else:
                            self.assertEqual(self.assertCode('busy', files.duplicate, '~/proj/app.py').status, 409)
                    self.assertEqual(set(folder.iterdir()), before)
            self.assertEqual(len(held), 2)
        finally:
            for fd in held:
                os.close(fd)

    def test_copy_and_duplicate_discard_failed_file_or_tree(self):
        target = self.root / 'dest'
        target.mkdir()
        project = self.root / 'proj'
        readonly = project / 'a-read-only'
        readonly.mkdir()
        (readonly / 'first.txt').write_bytes(b'complete sibling')
        (readonly / 'link').symlink_to(self.outside / 'loot.txt')
        readonly.chmod(0o500)
        write = files.write_all
        try:
            for path, failing_data in (('~/proj/app.py', b'print(1)\n'), ('~/proj', b'# hi\n')):
                for action in ('copy', 'duplicate'):
                    with self.subTest(path=path, action=action):
                        folder = target if action == 'copy' else (project if path.endswith('app.py') else self.root)
                        before = set(folder.iterdir())

                        def fail_leaf(fd, data):
                            if data == failing_data:
                                write(fd, data[:2])
                                added = set(folder.iterdir()) - before
                                self.assertEqual(len(added), 2)
                                self.assertTrue(all(p.name.startswith('.tether-copy-') for p in added))
                                raise OSError(errno.ENOSPC, 'test disk full')
                            write(fd, data)

                        with mock.patch.object(files, 'write_all', side_effect=fail_leaf):
                            if action == 'copy':
                                result = files.transfer([path], '~/dest', False)
                                self.assertEqual(result['done'], [])
                                self.assertEqual(result['failed'], [{'path': path, 'error': 'The disk is full.'}])
                            else:
                                self.assertEqual(self.assertCode('failed', files.duplicate, path).status, 507)
                        self.assertEqual(set(folder.iterdir()), before)
                        self.assertEqual((project / 'app.py').read_bytes(), b'print(1)\n')
                        self.assertEqual((project / 'sub' / 'notes.md').read_bytes(), b'# hi\n')
                        self.assertEqual((self.outside / 'loot.txt').read_bytes(), b'outside')
        finally:
            readonly.chmod(0o700)

    def test_copy_is_unpublished_when_flush_fails(self):
        path = '~/proj/app.py'
        before = set((self.root / 'proj').iterdir())
        with mock.patch.object(files.os, 'fsync', side_effect=OSError(errno.ENOSPC, 'test disk full')):
            self.assertEqual(self.assertCode('failed', files.duplicate, path).status, 507)
        self.assertEqual(set((self.root / 'proj').iterdir()), before)

    def test_staged_copy_stays_out_of_other_files_requests(self):
        write = files.write_all
        items = files.stat_path('~')['items']

        def inspect_stage(fd, data):
            if data != b'# hi\n':
                write(fd, data)
                return
            write(fd, data[:2])
            stage, = (p for p in self.root.iterdir() if p.name.startswith('.tether-copy-') and p.is_dir())
            alias = self.root / 'working-copy'
            self.assertEqual(files.stat_path('~')['items'], items)
            alias.symlink_to(stage)
            try:
                self.assertNotIn(stage.name, self.names())
                self.assertNotIn(alias.name, self.names())
                self.assertEqual(files.search('~', stage.name, hidden=True)['hits'], [])
                self.assertEqual(files.size_of(['~/proj'])['files'], 2)
                self.assertCode('missing', files.stat_path, f'~/{stage.name}/sub/notes.md')
                self.assertCode('missing', files.rename, '~/working-copy/sub/notes.md', 'final.txt')
                self.assertTrue(stage.is_dir(), 'listing must keep an active stage')
            finally:
                alias.unlink()
            write(fd, data[2:])

        with mock.patch.object(files, 'write_all', side_effect=inspect_stage):
            self.assertEqual(files.duplicate('~/proj')['name'], 'proj (2)')
        self.assertEqual((self.root / 'proj (2)' / 'sub' / 'notes.md').read_bytes(), b'# hi\n')

    def test_copy_and_duplicate_keep_read_only_root_modes(self):
        target = self.root / 'dest'
        target.mkdir()
        for mode in (0o500, 0o555):
            with self.subTest(mode=oct(mode)):
                source = self.root / f'read-only-{mode:o}'
                source.mkdir()
                (source / 'leaf.txt').write_bytes(b'complete')
                source.chmod(mode)
                path = '~/' + source.name
                copied = files.transfer([path], '~/dest', False)
                self.assertEqual(copied['failed'], [])
                duplicate = files.duplicate(path)
                for folder in (source, target / source.name, self.root / duplicate['name']):
                    self.assertEqual(stat.S_IMODE(folder.stat().st_mode), mode)
                    self.assertEqual((folder / 'leaf.txt').read_bytes(), b'complete')

    def test_folder_copy_does_not_flush_each_leaf(self):
        with mock.patch.object(files.os, 'fsync', wraps=os.fsync) as flush:
            files.duplicate('~/proj')
        self.assertLessEqual(flush.call_count, 1)

    def test_browsing_reclaims_interrupted_file_and_folder_copies(self):
        program = """
import os
import sys
import files

def pause(fd, data):
    os.write(fd, data[:2])
    print('partial', flush=True)
    sys.stdin.read(1)

files.write_all = pause
files.duplicate(sys.argv[1], sys.argv[2])
"""
        for path, folder in (('~/proj/app.py', self.root / 'proj'), ('~/proj', self.root)):
            with self.subTest(path=path):
                before = set(folder.iterdir())
                with subprocess.Popen([sys.executable, '-c', program, path, str(self.root)],
                                      cwd=Path(files.__file__).parent, stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, text=True) as worker:
                    try:
                        readable, _, _ = select.select([worker.stdout], [], [], 5)
                        self.assertTrue(readable, 'copy did not reach its first write')
                        self.assertEqual(worker.stdout.readline().strip(), 'partial')
                        staged = set(folder.iterdir()) - before
                        self.assertEqual(len(staged), 2)
                        self.assertTrue(all(p.name.startswith('.tether-copy-') for p in staged))
                        folder_text = files.shown(folder, self.root)
                        for entry in staged:
                            self.assertNotIn(entry.name, self.names(folder_text))
                        self.assertEqual(set(folder.iterdir()) - before, staged, 'the worker still holds its lease')
                    finally:
                        worker.terminate()
                        worker.wait(timeout=5)
                self.assertEqual(set(folder.iterdir()) - before, staged)
                self.names(folder_text)
                self.assertEqual(set(folder.iterdir()), before)
                self.assertEqual((self.root / 'proj' / 'app.py').read_bytes(), b'print(1)\n')

    def test_browsing_reclaims_unrecorded_copies_only_after_the_writer_stops(self):
        program = """
import sys
import files

open_destination = files.open_copy_destination

def pause():
    print('staged', flush=True)
    sys.stdin.read(1)

def pause_at_stage(folder, name, st):
    top_level = name.startswith(files.COPY_STAGE_PREFIX)
    if top_level and sys.argv[3] == 'before':
        pause()
    fd = open_destination(folder, name, st)
    if top_level and sys.argv[3] == 'after':
        pause()
    return fd

files.open_copy_destination = pause_at_stage
files.duplicate(sys.argv[1], sys.argv[2])
"""
        project = self.root / 'proj'
        source = {p: p.read_bytes() for p in project.rglob('*') if p.is_file()}
        for path, folder, when in (('~/proj/app.py', project, 'after'),
                                    ('~/proj', self.root, 'after'),
                                    ('~/proj/app.py', project, 'before')):
            with self.subTest(path=path, when=when):
                before = set(folder.iterdir())
                folder_text = files.shown(folder, self.root)
                names = self.names(folder_text)
                with subprocess.Popen([sys.executable, '-c', program, path, str(self.root), when],
                                      cwd=Path(files.__file__).parent, stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, text=True) as worker:
                    try:
                        readable, _, _ = select.select([worker.stdout], [], [], 5)
                        self.assertTrue(readable, 'copy did not reach stage creation')
                        self.assertEqual(worker.stdout.readline().strip(), 'staged')
                        added = set(folder.iterdir()) - before
                        lease, = (p for p in added if p.name.endswith(files.COPY_LEASE_SUFFIX))
                        self.assertEqual(lease.read_bytes(), b'')
                        stage = lease.with_name(lease.name.removesuffix(files.COPY_LEASE_SUFFIX))
                        self.assertEqual(added, {lease, stage} if when == 'after' else {lease})
                        if when == 'after':
                            if path == '~/proj':
                                self.assertEqual(list(stage.iterdir()), [])
                            else:
                                self.assertEqual(stage.read_bytes(), b'')
                        self.assertEqual(self.names(folder_text), names)
                        self.assertEqual(set(folder.iterdir()), before | added)
                    finally:
                        worker.kill()
                        worker.wait(timeout=5)
                self.assertEqual(set(folder.iterdir()), before | added)
                self.assertEqual(self.names(folder_text), names)
                self.assertEqual(set(folder.iterdir()), before)
                self.assertEqual({p: p.read_bytes() for p in project.rglob('*') if p.is_file()}, source)

    def test_browsing_preserves_stages_without_proof_they_can_be_reclaimed(self):
        payload = b'keep these bytes'
        folder = self.root / 'dest'
        folder.mkdir()
        for index, kind in enumerate(('non-empty file', 'non-empty directory', 'symlink', 'invalid record')):
            with self.subTest(kind=kind):
                case = folder / str(index)
                case.mkdir()
                stage = case / (files.COPY_STAGE_PREFIX + '1' * 32)
                lease = stage.with_name(stage.name + files.COPY_LEASE_SUFFIX)
                record = b'garbage' if kind == 'invalid record' else b''
                lease.write_bytes(record)
                lease.chmod(0o600)
                if kind == 'non-empty file':
                    stage.write_bytes(payload)
                elif kind == 'non-empty directory':
                    stage.mkdir()
                    (stage / 'leaf').write_bytes(payload)
                elif kind == 'symlink':
                    stage.symlink_to(self.outside / 'loot.txt')
                else:
                    stage.touch()

                self.assertEqual(self.names(files.shown(case, self.root)), [])
                self.assertEqual(set(case.iterdir()), {stage, lease})
                self.assertEqual(lease.read_bytes(), record)
                if kind == 'non-empty directory':
                    self.assertEqual((stage / 'leaf').read_bytes(), payload)
                elif kind == 'symlink':
                    self.assertEqual(stage.readlink(), self.outside / 'loot.txt')
                    self.assertEqual(stage.read_bytes(), b'outside')
                else:
                    self.assertEqual(stage.read_bytes(), b'' if record else payload)

    def test_copy_refuses_a_reclaimed_lease_and_keeps_any_replacement(self):
        target = self.root / 'dest'
        target.mkdir()
        path = '~/proj/app.py'
        replacement = b'other lease'
        real_open = os.open

        for action, folder in (('copy', target), ('duplicate', self.root / 'proj')):
            for replace in (False, True):
                with self.subTest(action=action, replace=replace):
                    before = set(folder.iterdir())
                    leases = []

                    def reclaim_first(name, flags, mode=0o777, *, dir_fd=None):
                        fd = real_open(name, flags, mode, dir_fd=dir_fd)
                        if isinstance(name, str) and name.endswith(files.COPY_LEASE_SUFFIX) and flags & os.O_EXCL:
                            try:
                                lease = folder / name
                                leases.append(lease)
                                self.names(files.shown(folder, self.root))
                                if replace:
                                    with lease.open('xb') as other:
                                        other.write(replacement)
                            except Exception:
                                os.close(fd)
                                raise
                        return fd

                    with mock.patch.object(files.os, 'open', side_effect=reclaim_first), \
                         mock.patch.object(files, 'open_copy_destination', wraps=files.open_copy_destination) as open_destination:
                        if action == 'copy':
                            result = files.transfer([path], '~/dest', False)
                            self.assertEqual(result['done'], [])
                            self.assertEqual(result['failed'], [{'path': path,
                                                                 'error': 'Another program held the copy. Try again.'}])
                        else:
                            self.assertEqual(self.assertCode('busy', files.duplicate, path).status, 409)
                        open_destination.assert_not_called()

                    lease, = leases
                    self.assertEqual(set(folder.iterdir()), before | ({lease} if replace else set()))
                    if replace:
                        self.assertEqual(lease.read_bytes(), replacement)

    def test_stale_copy_lease_does_not_remove_a_replacement(self):
        stage = self.root / ('.tether-copy-' + '1' * 32)
        stage.write_bytes(b'old stage')
        original = stage.stat()
        lease = stage.with_name(stage.name + '.lease')
        lease.write_bytes(f'tether-copy-v1 {original.st_dev} {original.st_ino}\n'.encode('ascii'))
        lease.chmod(0o600)
        stage.rename(self.root / 'old-stage')
        stage.write_bytes(b'other writer')
        self.names()
        self.assertEqual(stage.read_bytes(), b'other writer')
        self.assertFalse(lease.exists())

    def test_unsupported_exclusive_rename_fails_without_replacing(self):
        project = self.root / 'proj'
        target = project / 'existing.py'
        target.write_bytes(b'other writer')
        with mock.patch.object(files, '_rename_exclusive', None):
            for action, args in ((files.rename, (target.name,)), (files.duplicate, ())):
                with self.subTest(action=action.__name__):
                    error = self.assertCode('failed', action, '~/proj/app.py', *args)
                    self.assertEqual((error.status, str(error)), (500, UNSUPPORTED_RENAME_MESSAGE))
        self.assertEqual(target.read_bytes(), b'other writer')
        self.assertEqual((project / 'app.py').read_bytes(), b'print(1)\n')
        self.assertNotIn('app (2).py', self.names('~/proj'))

    def test_einval_from_exclusive_rename_and_probe_reports_unsupported(self):
        project = self.root / 'proj'
        destination = self.root / 'dest'
        destination.mkdir()
        (destination / 'app.py').write_bytes(b'other writer')
        before = {folder: sorted(os.listdir(folder)) for folder in (project, destination)}
        source = '~/proj/app.py'

        def unsupported(*args):
            ctypes.set_errno(errno.EINVAL)
            return -1

        with mock.patch.object(files, '_rename_exclusive', side_effect=unsupported):
            for action, args in ((files.rename, ('new.py',)), (files.duplicate, ())):
                with self.subTest(action=action.__name__):
                    error = self.assertCode('failed', action, source, *args)
                    self.assertEqual((error.status, str(error)), (500, UNSUPPORTED_RENAME_MESSAGE))
                    self.assertEqual(sorted(os.listdir(project)), before[project])
            for move in (True, False):
                with self.subTest(move=move):
                    result = files.transfer([source], '~/dest', move)
                    self.assertEqual(result['done'], [])
                    self.assertEqual(result['failed'], [{'path': source, 'error': UNSUPPORTED_RENAME_MESSAGE}])
                    for folder, entries in before.items():
                        self.assertEqual(sorted(os.listdir(folder)), entries)
        self.assertEqual((project / 'app.py').read_bytes(), b'print(1)\n')
        self.assertEqual((destination / 'app.py').read_bytes(), b'other writer')

    def test_einval_from_exclusive_rename_with_successful_probe_stays_generic(self):
        if files._rename_exclusive is None:
            self.skipTest('No exclusive rename symbol')
        rename = files._rename_exclusive
        project = self.root / 'proj'
        before = sorted(os.listdir(project))

        def invalid_name(src_fd, source, dst_fd, target, flags):
            if target == b'new.py':
                ctypes.set_errno(errno.EINVAL)
                return -1
            return rename(src_fd, source, dst_fd, target, flags)

        with mock.patch.object(files, '_rename_exclusive', side_effect=invalid_name) as exclusive:
            error = self.assertCode('failed', files.rename, '~/proj/app.py', 'new.py')
        self.assertEqual(exclusive.call_count, 2)
        self.assertIn('Invalid argument', str(error))
        self.assertEqual(sorted(os.listdir(project)), before)

    def test_einval_from_exclusive_rename_with_failed_probe_create_stays_generic(self):
        open_file = os.open
        project = self.root / 'proj'
        before = sorted(os.listdir(project))

        def refuse_probe(name, *args, **kwargs):
            if os.fsdecode(name).startswith('.tether-rn-'):
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
            return open_file(name, *args, **kwargs)

        def invalid_name(*args):
            ctypes.set_errno(errno.EINVAL)
            return -1

        with mock.patch.object(files.os, 'open', side_effect=refuse_probe), \
                mock.patch.object(files, '_rename_exclusive', side_effect=invalid_name) as exclusive:
            error = self.assertCode('failed', files.rename, '~/proj/app.py', 'new.py')
        exclusive.assert_called_once()
        self.assertIn('Invalid argument', str(error))
        self.assertEqual(sorted(os.listdir(project)), before)

    def test_einval_probe_does_not_remove_an_existing_probe_destination(self):
        if files._rename_exclusive is None:
            self.skipTest('No exclusive rename symbol')
        rename = files._rename_exclusive
        project = self.root / 'proj'
        probe_target = project / '.tether-rn-0123456789ab-dst'
        probe_target.write_bytes(b'other writer')
        before = sorted(os.listdir(project))

        def invalid_name(src_fd, source, dst_fd, target, flags):
            if target == b'new.py':
                ctypes.set_errno(errno.EINVAL)
                return -1
            return rename(src_fd, source, dst_fd, target, flags)

        with mock.patch.object(files.secrets, 'token_hex', return_value='0123456789ab'), \
                mock.patch.object(files, '_rename_exclusive', side_effect=invalid_name) as exclusive:
            error = self.assertCode('failed', files.rename, '~/proj/app.py', 'new.py')
        self.assertEqual(exclusive.call_count, 2)
        self.assertIn('Invalid argument', str(error))
        self.assertEqual(sorted(os.listdir(project)), before)
        self.assertEqual(probe_target.read_bytes(), b'other writer')

    def test_einval_from_renaming_a_folder_into_itself_stays_generic(self):
        if files._rename_exclusive is None:
            self.skipTest('No exclusive rename symbol')
        project = self.root / 'proj'
        subfolder = project / 'sub'
        before = sorted(os.listdir(subfolder))
        src_fd = os.open(project, files.DIR_FLAGS)
        self.addCleanup(os.close, src_fd)
        dst_fd = os.open(subfolder, files.DIR_FLAGS)
        self.addCleanup(os.close, dst_fd)

        with self.assertRaises(OSError) as caught:
            files.rename_noreplace('sub', 'inner', src_dir_fd=src_fd, dst_dir_fd=dst_fd)
        self.assertEqual(caught.exception.errno, errno.EINVAL)
        self.assertEqual(sorted(os.listdir(subfolder)), before)

    def test_copy_across_filesystems_and_refuse_move(self):
        try:
            temp = tempfile.TemporaryDirectory(prefix='tether-files-', dir='/dev/shm')
        except OSError as exc:
            self.skipTest(f'No writable second filesystem at /dev/shm: {exc.strerror}')
        with temp as target_dir:
            target = Path(target_dir).resolve()
            if target.stat().st_dev == self.root.stat().st_dev:
                self.skipTest('Source and destination are on the same filesystem')
            root = Path(os.path.commonpath((self.root, target)))
            project = self.root / 'proj'
            sources = [str(project / 'app.py'), str(project / 'sub')]
            moved = files.transfer(sources, str(target), True, root)
            self.assertEqual(moved['done'], [])
            self.assertEqual([failure['error'] for failure in moved['failed']],
                             ['Tether cannot move items between disks.'] * 2)
            self.assertEqual(list(target.iterdir()), [])
            copied = files.transfer(sources, str(target), False, root)
            self.assertEqual(copied['failed'], [])
            self.assertEqual(set(p.name for p in target.iterdir()), {'app.py', 'sub'})
            self.assertEqual((target / 'app.py').read_bytes(), (project / 'app.py').read_bytes())
            self.assertEqual((target / 'sub' / 'notes.md').read_bytes(), (project / 'sub' / 'notes.md').read_bytes())
            self.assertEqual(copied['skipped'], {'secret': 1})

    def test_named_pipe_does_not_hang_reads_or_copies(self):
        os.mkfifo(self.root / 'proj' / 'pipe')  # opening a FIFO to read blocks until a writer comes
        result = {}

        def run():
            result['dup'] = self.codeOf(files.duplicate, '~/proj/pipe')
            result['raw'] = self.codeOf(files.open_read, files.files_root(), files.files_root() / 'proj' / 'pipe')
        import threading
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(5)
        self.assertFalse(worker.is_alive(), 'a FIFO blocked the thread')
        self.assertEqual(result, {'dup': 'invalid', 'raw': 'invalid'})

    def codeOf(self, function, *args):
        try:
            function(*args)
        except files.FilesError as exc:
            return exc.code
        return None

    def test_copy_folder_skips_secrets_and_refuses_into_itself(self):
        result = files.duplicate('~/proj')
        self.assertEqual(result['name'], 'proj (2)')
        self.assertEqual(result['skipped'], {'secret': 3})
        self.assertEqual(sorted(os.listdir(self.root / 'proj (2)')), ['app.py', 'sub'])
        self.assertEqual(sorted(os.listdir(self.root / 'proj (2)' / 'sub')), ['notes.md'])
        self.assertCode('invalid', files.transfer, ['~/proj'], '~/proj/sub', True)
        self.assertCode('invalid', files.transfer, ['~/proj'], '~/proj', False)

    def test_move_in_same_folder_keeps_the_item(self):
        result = files.transfer(['~/proj/app.py'], '~/proj', True)
        self.assertEqual(result['done'], [{'from': '~/proj/app.py', 'path': '~/proj/app.py'}])

    def test_batch_is_checked_before_any_change(self):
        (self.root / 'dest').mkdir()
        self.assertCode('missing', files.transfer, ['~/proj/app.py', '~/proj/nope'], '~/dest', True)
        self.assertTrue((self.root / 'proj' / 'app.py').exists())
        self.assertCode('missing', files.delete, ['~/proj/app.py', '~/nope'])
        self.assertTrue((self.root / 'proj' / 'app.py').exists())

    # ---- trash ----

    def test_delete_moves_to_trash_with_info(self):
        (self.root / 'proj' / 'my file é.txt').write_text('bye')
        result = files.delete(['~/proj/my file é.txt'])
        self.assertEqual(result, {'done': [{'from': '~/proj/my file é.txt', 'trash_name': 'my file é.txt'}], 'failed': []})
        trash = self.root / '.local' / 'share' / 'Trash'
        self.assertFalse((self.root / 'proj' / 'my file é.txt').exists())
        self.assertEqual((trash / 'files' / 'my file é.txt').read_text(), 'bye')
        info = (trash / 'info' / 'my file é.txt.trashinfo').read_text().splitlines()
        self.assertEqual(info[0], '[Trash Info]')
        self.assertEqual(info[1], 'Path=' + str(self.root / 'proj').replace(' ', '%20') + '/my%20file%20%C3%A9.txt')
        self.assertRegex(info[2], r'^DeletionDate=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$')
        (self.root / 'proj' / 'my file é.txt').write_text('again')
        self.assertEqual(files.delete(['~/proj/my file é.txt'])['done'][0]['trash_name'], 'my file é (2).txt')
        self.assertTrue((trash / 'info' / 'my file é (2).txt.trashinfo').exists())
        self.assertEqual(files.delete(['~/proj/sub'])['done'][0]['trash_name'], 'sub')
        self.assertTrue((trash / 'files' / 'sub' / 'id_rsa').exists())  # moved with its folder, never read

    def test_restore_undoes_a_delete(self):
        trash = self.root / '.local' / 'share' / 'Trash'
        moved = files.delete(['~/proj/app.py', '~/proj/sub'])['done']
        result = files.restore(moved)
        self.assertEqual(result, {'done': [{'from': '~/proj/app.py', 'path': '~/proj/app.py'},
                                           {'from': '~/proj/sub', 'path': '~/proj/sub'}], 'failed': []})
        self.assertTrue((self.root / 'proj' / 'app.py').exists())
        self.assertTrue((self.root / 'proj' / 'sub' / 'id_rsa').exists())
        self.assertEqual((list((trash / 'files').iterdir()), list((trash / 'info').iterdir())), ([], []))
        self.assertIn('not in the trash', files.restore(moved)['failed'][0]['error'])

    def test_restore_refuses_other_places_and_never_overwrites(self):
        moved = files.delete(['~/proj/app.py'])['done']
        name = moved[0]['trash_name']
        for wrong in ('~/other.py', '~/.ssh/app.py', '~/../app.py'):
            result = files.restore([{'from': wrong, 'trash_name': name}])
            self.assertEqual((result['done'], len(result['failed'])), ([], 1), wrong)
        self.assertEqual(files.restore([{'from': '~/proj/app.py', 'trash_name': '../info/x'}])['done'], [])
        (self.root / 'proj' / 'app.py').write_text('newer')
        self.assertIn('already here', files.restore(moved)['failed'][0]['error'])
        self.assertEqual((self.root / 'proj' / 'app.py').read_text(), 'newer')
        self.assertTrue((self.root / '.local' / 'share' / 'Trash' / 'files' / name).exists())
        self.assertCode('invalid', files.restore, [])
        self.assertCode('invalid', files.restore, [{'trash_name': name}])

    # ---- upload ----

    def test_upload_streams_in_chunks(self):
        size = 3 * files.CHUNK + 123
        body = Reader(size)
        result = files.upload(body, str(size), '~/proj', 'big.bin')
        self.assertEqual(result, {'path': '~/proj/big.bin', 'name': 'big.bin', 'size': size})
        self.assertEqual((self.root / 'proj' / 'big.bin').stat().st_size, size)
        self.assertLessEqual(max(body.reads), files.CHUNK)
        self.assertEqual(len(body.reads), 4)

    def test_upload_limit_and_short_body(self):
        body = Reader(10)
        with mock.patch.object(files, 'UPLOAD_LIMIT', 9):
            self.assertCode('too-large', files.upload, body, 10, '~/proj', 'a.bin')
        self.assertEqual(body.reads, [])  # refused before reading
        self.assertEqual(files.UPLOAD_LIMIT, 2 * 1024 ** 3)
        self.assertCode('length', files.upload, Reader(1), None, '~/proj', 'a.bin')
        self.assertCode('invalid', files.upload, Reader(10, stop_at=4), 10, '~/proj', 'cut.bin')
        self.assertFalse((self.root / 'proj' / 'cut.bin').exists())  # the partial file is removed
        self.assertEqual(files.upload(Reader(0), 0, '~/proj', 'empty.txt')['size'], 0)

    def test_upload_percent_encoded_names_through_the_handler(self):
        handler = FakeHandler(headers={'Content-Length': '5', 'X-Folder': '~/proj', 'X-Filename': '%E2%9C%93%20r%C3%A9sum%C3%A9.pdf'},
                              body=b'hello')
        files.serve_post(handler, '/mobile/api/files/upload')
        self.assertEqual((handler.status, handler.answer['name']), (200, '✓ résumé.pdf'))
        self.assertEqual((self.root / 'proj' / '✓ résumé.pdf').read_bytes(), b'hello')
        for bad in ('%FF.txt', 'a%2Fb.txt', '..', ''):
            handler = FakeHandler(headers={'Content-Length': '1', 'X-Folder': '~/proj', 'X-Filename': bad}, body=b'x')
            files.serve_post(handler, '/mobile/api/files/upload')
            self.assertEqual((handler.status, handler.answer['code']), (400, 'invalid'), bad)
            self.assertTrue(handler.close_connection)
        handler = FakeHandler(headers={'Content-Length': str(2 * 1024 ** 3 + 1), 'X-Folder': '~/proj', 'X-Filename': 'a'})
        files.serve_post(handler, '/mobile/api/files/upload')
        self.assertEqual(handler.status, 413)

    # ---- reads ----

    def test_list_sort_and_kinds(self):
        (self.root / 'proj' / 'zeta.png').write_bytes(b'\x89PNG' + b'0' * 100)
        listing = files.list_folder('~/proj', sort='size', order='desc')
        self.assertEqual([entry['name'] for entry in listing['entries']], ['sub', 'zeta.png', 'app.py'])
        self.assertEqual(listing['entries'][1]['kind'], 'image')
        self.assertIsNone(listing['entries'][0]['size'])
        self.assertCode('invalid', files.list_folder, '~/proj', False, 'colour')

    def test_preview_kinds(self):
        (self.root / 'pic.png').write_bytes(b'\x89PNG')
        (self.root / 'blob.bin').write_bytes(b'\0\1\2')
        (self.root / 'long.txt').write_text('line\n' * 3000)
        self.assertEqual(files.preview('~/pic.png')['url'], '/mobile/api/files/raw?path=~/pic.png')
        self.assertEqual(files.preview('~/blob.bin')['reason'], 'binary')
        long = files.preview('~/long.txt')
        self.assertEqual((len(long['lines']), long['truncated']), (2000, True))
        self.assertEqual(files.preview('~/proj')['reason'], 'folder')

    def test_raw_download_headers(self):
        (self.root / 'proj' / 'naïve file.txt').write_text('abc')
        handler = FakeHandler(headers={})
        files.send_raw(handler, '~/proj/naïve file.txt', True, self.root)
        self.assertEqual(handler.wfile.getvalue(), b'abc')
        self.assertIn("filename*=UTF-8''na%C3%AFve%20file.txt", handler.sent['Content-Disposition'])
        self.assertEqual(handler.sent['Content-Security-Policy'], 'sandbox')
        handler = FakeHandler(headers={'Range': 'bytes=1-'})
        files.send_raw(handler, '~/proj/naïve file.txt', False, self.root)
        self.assertEqual((handler.status, handler.wfile.getvalue(), handler.sent['Content-Disposition']), (206, b'bc', 'inline'))
        self.assertEqual(handler.sent['Content-Type'], 'text/plain; charset=utf-8')

    def thumb(self, path, size='small', headers=None, action='thumb'):
        handler = FakeHandler(f'/mobile/api/files/{action}?path={quote(path)}&size={size}', headers)
        files.serve_get(handler, f'/mobile/api/files/{action}')
        return handler

    def test_thumb_is_small_kept_and_revalidated(self):
        picture = self.root / 'proj' / 'shot.png'
        picture.write_bytes(b'one')
        with mock.patch.object(file_thumbs.image_shrink, 'thumbnail', side_effect=lambda data, side: webp(side, len(data))) as make:
            first = self.thumb('~/proj/shot.png')
            self.assertEqual((first.status, first.wfile.getvalue()), (200, webp(256, 3)))
            self.assertEqual(first.sent['Content-Type'], 'image/webp')
            self.assertEqual(first.sent['Cache-Control'], 'private, no-cache')
            self.assertEqual(self.thumb('~/proj/shot.png').wfile.getvalue(), webp(256, 3))
            self.assertEqual(make.call_count, 1)
            again = self.thumb('~/proj/shot.png', headers={'If-None-Match': first.sent['ETag']})
            self.assertEqual((again.status, again.wfile.getvalue()), (304, b''))
            self.assertEqual(self.thumb('~/proj/shot.png', 'large').wfile.getvalue(), webp(1024, 3))
            picture.write_bytes(b'other')
            changed = self.thumb('~/proj/shot.png', headers={'If-None-Match': first.sent['ETag']})
            self.assertEqual((changed.status, changed.wfile.getvalue()), (200, webp(256, 5)))
        kept = [item for item in file_thumbs.paths.FILE_THUMBS.iterdir() if item.name != file_thumbs.MARK]
        self.assertEqual(len(kept), 3)
        self.assertEqual({stat.S_IMODE(item.stat().st_mode) for item in kept}, {0o600})

    def test_thumb_refuses_what_raw_refuses(self):
        (self.root / '.ssh' / 'shot.png').write_bytes(b'x')
        (self.root / 'proj' / 'sub' / 'big.png').write_bytes(b'x' * 20)
        (self.outside / 'out.png').write_bytes(b'x')
        files.set_secrets(True)
        with mock.patch.object(file_thumbs.image_shrink, 'thumbnail', return_value=None) as make, \
                mock.patch.object(files, 'IMAGE_LIMIT', 10):
            for path, code in (('~/.ssh/shot.png', 'secret'), ('~/ssh-link/shot.png', 'secret'), ('~/escape/out.png', 'outside'),
                               ('~/proj', 'no-thumb'), ('~/proj/app.py', 'no-thumb'), ('~/proj/sub/big.png', 'too-large')):
                with self.subTest(path=path):
                    self.assertEqual(self.thumb(path).answer['code'], code)
            self.assertEqual(self.thumb('~/proj/app.py', 'huge').answer['code'], 'invalid')
            make.assert_not_called()
            (self.root / 'proj' / 'logo.svg').write_text('<svg/>')
            answer = self.thumb('~/proj/logo.svg')
        self.assertEqual((answer.status, answer.answer['code']), (415, 'no-thumb'))

    def test_two_requests_for_one_picture_encode_it_once(self):
        gate, calls = threading.Event(), []

        def make(data, side):
            calls.append(side)
            gate.wait(5)
            return webp(side, 1)
        found = []
        with mock.patch.object(file_thumbs.image_shrink, 'thumbnail', side_effect=make):
            workers = [threading.Thread(target=lambda: found.append(file_thumbs.get('same', 256, lambda: b'x'))) for _ in range(3)]
            for worker in workers:
                worker.start()
            gate.set()
            for worker in workers:
                worker.join(5)
        self.assertEqual((calls, found), ([256], [webp(256, 1)] * 3))
        self.assertEqual(file_thumbs._running, {})

    def test_kept_thumbs_stay_under_the_limit(self):
        folder = file_thumbs.paths.FILE_THUMBS
        names = [f'{at:040x}' for at in range(9)] + [f'{9:040x}.0123abcd.part']
        for at, name in enumerate(names):
            file_thumbs._write(name, b'x' * 100)
            os.utime(folder / name, (at + 1, at + 1))
        # Not Tether's copies: they do not count and they stay, also when they are older and larger.
        others = [folder / 'holiday.webp', folder / ('a' * 41), folder / ('b' * 40), folder / file_thumbs.MARK]
        for other in others[:2]:
            other.write_bytes(b'x' * 5000)
        others[2].mkdir()
        for other in others:
            os.utime(other, (0, 0))
        kept = lambda: sorted(item.name for item in folder.iterdir() if item not in others)
        file_thumbs.prune(1000)
        self.assertEqual(kept(), names)
        file_thumbs.prune(900)
        self.assertEqual(kept(), names[3:])
        self.assertTrue(all(other.exists() for other in others))

    def test_thumbs_never_touch_a_folder_with_other_files(self):
        folder, name = file_thumbs.paths.FILE_THUMBS, 'c' * 40
        folder.mkdir(parents=True)
        (folder / name).write_bytes(b'not a picture')
        make = mock.patch.object(file_thumbs.image_shrink, 'thumbnail', side_effect=lambda data, side: webp(side, 1))
        with make:
            self.assertEqual(file_thumbs.get('d' * 40, 256, lambda: b'x'), webp(256, 1))
        file_thumbs.prune(0)
        self.assertEqual([item.name for item in folder.iterdir()], [name])
        (folder / name).unlink()
        with make:  # an empty folder is fine
            file_thumbs.get('d' * 40, 256, lambda: b'x')
        self.assertEqual({item.name for item in folder.iterdir()}, {'d' * 40, file_thumbs.MARK})

    def test_kept_copy_is_read_only_from_a_marked_folder_and_a_small_regular_file(self):
        folder, name, good = file_thumbs.paths.FILE_THUMBS, 'c' * 40, webp(256, 1)
        file_thumbs._write(name, good)
        self.assertEqual(file_thumbs._read(name), good)
        with mock.patch.object(file_thumbs, 'COPY_BYTES', len(good) - 1):
            self.assertIsNone(file_thumbs._read(name))
            file_thumbs._write('d' * 40, good)
        self.assertFalse((folder / ('d' * 40)).exists())
        (self.outside / 'copy').write_bytes(good)
        (folder / ('e' * 40)).symlink_to(self.outside / 'copy')
        self.assertIsNone(file_thumbs._read('e' * 40))
        os.mkfifo(folder / ('f' * 40))
        self.assertIsNone(file_thumbs._read('f' * 40))
        mark = folder / file_thumbs.MARK
        mark.unlink()
        self.assertIsNone(file_thumbs._read(name))
        (self.outside / 'mark').write_bytes(b'')
        mark.symlink_to(self.outside / 'mark')
        self.assertIsNone(file_thumbs._read(name))
        file_thumbs._write('d' * 40, good)
        file_thumbs.prune(0)
        self.assertFalse((folder / ('d' * 40)).exists())
        self.assertTrue((folder / name).exists())

    def test_a_link_at_the_cache_name_is_not_used_and_closes_nothing_else(self):
        link = self.root / 'cache/file-thumbs'
        link.parent.mkdir()
        (self.root / 'proj' / 'shot.png').write_bytes(b'one')
        for target in (self.root / 'proj', self.root):
            with self.subTest(target=target.name), mock.patch.object(file_thumbs.paths, 'FILE_THUMBS', link), \
                    mock.patch.object(file_thumbs.image_shrink, 'thumbnail', side_effect=lambda data, side: webp(side, 1)):
                link.symlink_to(target)
                before = self.names('~/proj')
                self.assertEqual(self.thumb('~/proj/shot.png').status, 200)
                self.assertEqual(self.names('~/proj'), before)
                self.assertEqual(files.preview('~/proj/app.py')['kind'], 'text')
                self.assertEqual(files.media_files.resolve('app.py', self.root / 'proj', self.root)[0], self.root / 'proj/app.py')
                self.assertFalse((target / file_thumbs.MARK).exists())
                self.assertCode('secret', files.list_folder, '~/cache/file-thumbs')
                link.unlink()

    def test_thumb_is_served_when_the_disk_refuses_every_write(self):
        (self.root / 'proj' / 'shot.png').write_bytes(b'one')
        refuse = PermissionError(13, 'Permission denied')
        with mock.patch.object(file_thumbs.image_shrink, 'thumbnail', side_effect=lambda data, side: webp(side, 1)), \
                mock.patch.object(file_thumbs.os, 'replace', side_effect=refuse), \
                mock.patch.object(file_thumbs.os, 'unlink', side_effect=refuse):
            answer = self.thumb('~/proj/shot.png')
        self.assertEqual((answer.status, answer.wfile.getvalue()), (200, webp(256, 1)))

    def test_search_limits(self):
        for number in range(30):
            (self.root / 'proj' / ('match-%02d.txt' % number)).write_text('')
        (self.root / 'proj' / 'node_modules').mkdir()
        (self.root / 'proj' / 'node_modules' / 'match-deep.txt').write_text('')
        with mock.patch.object(files, 'SEARCH_HITS', 10):
            result = files.search('~', 'MATCH')
        self.assertEqual((len(result['hits']), result['truncated']), (10, True))
        result = files.search('~', 'match')
        self.assertNotIn('match-deep.txt', [hit['name'] for hit in result['hits']])
        self.assertEqual(result['hits'][0]['path'], '~/proj/match-00.txt')
        self.assertCode('invalid', files.search, '~', '')

    def test_search_ranks_the_best_name_first(self):
        deep = self.root / 'proj' / 'docs' / 'old'
        deep.mkdir(parents=True)
        for name in ('my-report.txt', 'unreported.txt', 'report', 'report 10.txt', 'report 2.txt'):
            (self.root / 'proj' / 'docs' / name).write_text('')
        (deep / 'report.md').write_text('')
        names = lambda q: [hit['name'] for hit in files.search('~', q)['hits']]
        self.assertEqual(names('report'), ['report', 'report.md', 'report 2.txt', 'report 10.txt', 'my-report.txt', 'unreported.txt'])
        self.assertEqual(names('txt my'), ['my-report.txt'])  # every word, in any order
        self.assertEqual(names('report*.txt'), ['report 2.txt', 'report 10.txt'])
        self.assertEqual(names('old/rep'), ['report.md'])
        self.assertEqual(names('[a'), [])
        self.assertCode('invalid', files.search, '~', '   ')

    def test_search_counts_the_secret_folders_it_left_out(self):
        for folder in ('proj/.aws', 'proj/.git', 'proj/sub/.ssh'):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
            (self.root / folder / 'needle').write_text('')
        skipped = lambda *args: files.search('~/proj', *args)['skipped']['secret']
        self.assertEqual(skipped('needle'), 0)  # hidden files are off: these folders are left out as hidden
        self.assertEqual(skipped('needle', True), 2)  # .git is no place for a search, like node_modules
        self.assertEqual(skipped('ssh', True), 2)
        self.assertEqual(files.search('~/proj', 'needle', True)['hits'], [])
        with mock.patch.object(files, 'secrets_state', return_value={'on': True, 'expires_at': 0}):
            self.assertEqual(skipped('needle'), 2)
            self.assertEqual(files.search('~/proj', 'needle')['hits'], [])

    def test_search_matches_accents_in_either_form(self):
        (self.root / 'proj' / 're\u0301sume\u0301.pdf').write_text('')
        self.assertEqual(len(files.search('~', 'r\u00e9sum\u00e9')['hits']), 1)

    def test_names_sort_by_number(self):
        for number in (10, 2, 1):
            (self.root / 'proj' / ('shot %d.png' % number)).write_bytes(b'')
        names = [entry['name'] for entry in files.list_folder('~/proj')['entries'] if entry['kind'] == 'image']
        self.assertEqual(names, ['shot 1.png', 'shot 2.png', 'shot 10.png'])

    def test_places(self):
        prefs_sync.save({'files.pinned': ['~/proj', '~/gone', '~/.ssh', '~/../elsewhere']})
        rows = [{'session': '%1', 'name': 'one', 'agent': 'claude', 'cwd': str(self.root / 'proj')},
                {'session': '%2', 'name': 'two', 'agent': 'codex', 'cwd': str(self.outside)},
                {'session': '%3', 'name': 'three', 'agent': 'shell', 'cwd': str(self.root / '.ssh')}]
        result = files.places(rows)
        self.assertEqual(result['pinned'], [{'path': '~/proj', 'name': 'proj', 'exists': True},
                                            {'path': '~/gone', 'name': 'gone', 'exists': False}])
        self.assertEqual(result['sessions'], [{'session': '%1', 'name': 'one', 'agent': 'claude', 'cwd': '~/proj'}])
        self.assertGreater(result['disk']['total'], 0)
        with self.assertRaises(ValueError):
            prefs_sync.save({'files.pinned': [1]})

    @unittest.skipUnless(shutil.which('git'), 'git is not installed')
    def test_git_badges(self):
        repo = self.root / 'proj'
        run = lambda *args: subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-C', str(repo), *args],
                                           check=True, capture_output=True)
        run('init', '-q')
        run('add', 'app.py', 'sub/notes.md')
        run('commit', '-qm', 'one')
        (repo / 'app.py').write_text('print(2)\n')
        (repo / 'new.py').write_text('x')
        (repo / 'staged.py').write_text('y')
        run('add', 'staged.py')
        (repo / 'fresh').mkdir()
        (repo / 'fresh' / 'f.txt').write_text('z')
        badges = {entry['name']: entry['git'] for entry in files.list_folder('~/proj')['entries']}
        self.assertEqual(badges, {'app.py': 'M', 'new.py': '?', 'staged.py': 'A', 'fresh': '?', 'sub': None})
        (repo / 'sub' / 'notes.md').write_text('changed')
        self.assertEqual(files.list_folder('~/proj')['entries'][1]['git'], 'M')  # sub, after fresh
        self.assertEqual(files.list_folder('~/proj')['repo'], '~/proj')
        self.assertEqual(files.list_folder('~/proj/sub')['entries'][0]['git'], 'M')
        info = files.stat_path('~/proj/app.py')['git']
        self.assertEqual((info['repo'], info['state']), ('~/proj', 'M'))
        self.assertIsNone(files.stat_path('~/proj')['git']['state'])
        self.assertIsNone(files.list_folder('~')['repo'])

    def test_post_routes_answer_json_errors(self):
        handler = FakeHandler(headers={'Content-Length': '30'}, body=json.dumps({'paths': ['~/nope']}).encode().ljust(30))
        files.serve_post(handler, '/mobile/api/files/delete')
        self.assertEqual((handler.status, handler.answer['code']), (404, 'missing'))
        body = json.dumps({'on': True}).encode()
        handler = FakeHandler(headers={'Content-Length': str(len(body))}, body=body)
        files.serve_post(handler, '/mobile/api/files/secrets')
        self.assertEqual(handler.answer, {'on': True, 'expires_at': self.now + 600})


if __name__ == '__main__':
    unittest.main()

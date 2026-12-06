import unittest_isolated  # noqa: F401  (isolate before project fixtures)
import builtins
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
import errno
import fcntl
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import paths
import projects
import projects_api


PID = 'a1b2c3d4e5f6'
ALIAS = 'b1b2c3d4e5f6'
WAIT = 5


class ProjectSettingsTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'TETHER', self.home / 'tether'))
        self.folder = projects.bundle(PID)

    def post(self, route, fields, *, pid=PID):
        raw = json.dumps({'project': pid, **fields}).encode()
        handler = SimpleNamespace(path=f'{projects_api.PREFIX}{route}',
                                  headers={'Content-Length': str(len(raw))}, rfile=io.BytesIO(raw), respond=Mock())
        projects_api.post(handler, self.home)
        return handler.respond.call_args.args

    def state(self):
        handler = SimpleNamespace(path=f'{projects_api.PREFIX}project?session=%243', respond=Mock())
        tmux = Mock(return_value=SimpleNamespace(returncode=0, stdout=f'$3\tExample\t{PID}\n'))
        projects_api.get(handler, run=tmux, home=self.home)
        status, body = handler.respond.call_args.args
        self.assertEqual(status, 200, body)
        return body

    def overlapping_posts(self, first, second, *, second_pid=PID):
        return self.overlap(lambda: self.post(*first), lambda: self.post(*second, pid=second_pid))

    def overlap(self, first, second, *, creating_bundle=False):
        first_ready = threading.Event()
        second_done_or_waiting = threading.Event()
        request = threading.local()
        metadata = self.folder / 'project.json'
        replace, flock, mkdir = os.replace, fcntl.flock, Path.mkdir

        def wait_for_second():
            if getattr(request, 'first', False) and not first_ready.is_set():
                first_ready.set()
                if not second_done_or_waiting.wait(WAIT):
                    raise AssertionError('The overlapping operation did not reach the project.')

        def replace_after_overlap(source, target, *args, **kwargs):
            if not creating_bundle and target == metadata:
                wait_for_second()
            return replace(source, target, *args, **kwargs)

        def mkdir_after_overlap(folder, *args, **kwargs):
            if creating_bundle and folder == self.folder:
                wait_for_second()
            return mkdir(folder, *args, **kwargs)

        def report_lock_contention(fd, operation):
            if getattr(request, 'second', False) and operation in (fcntl.LOCK_EX, fcntl.LOCK_SH):
                # Let the first request finish when the second cannot enter. On the
                # old store, the second completes while the first is still paused.
                try:
                    return flock(fd, operation | fcntl.LOCK_NB)
                except BlockingIOError:
                    second_done_or_waiting.set()
            return flock(fd, operation)

        def first_request():
            request.first = True
            return first()

        def second_request():
            request.second = True
            try:
                return second()
            finally:
                second_done_or_waiting.set()

        with (patch.object(os, 'replace', replace_after_overlap),
              patch.object(Path, 'mkdir', mkdir_after_overlap),
              patch.object(fcntl, 'flock', report_lock_contention), ThreadPoolExecutor(max_workers=2) as workers):
            earlier = workers.submit(first_request)
            self.assertTrue(first_ready.wait(WAIT), 'The first operation did not reach the checkpoint.')
            later = workers.submit(second_request)
            return earlier.result(WAIT), later.result(WAIT)

    def test_one_of_two_budget_requests_from_the_same_revision_wins(self):
        saved, conflict = self.overlapping_posts(('budget', {'revision': 0, 'chars': 2000}),
                                                 ('budget', {'revision': 0, 'chars': 3000}))
        self.assertEqual((saved[0], conflict[0]), (200, 409))
        state = self.state()
        self.assertEqual((saved[1]['revision'], state['revision'], state['budget']), (1, 1, 2000))

    def test_a_linked_bundle_and_its_original_use_the_same_revision(self):
        self.folder.mkdir(parents=True)
        projects.bundle(ALIAS).symlink_to(self.folder, target_is_directory=True)
        saved, conflict = self.overlapping_posts(('budget', {'revision': 0, 'chars': 2000}),
                                                 ('budget', {'revision': 0, 'chars': 3000}), second_pid=ALIAS)
        self.assertEqual((saved[0], conflict[0]), (200, 409))
        self.assertEqual(projects.meta(ALIAS)['budget'], 2000)

    def test_instructions_and_budget_share_the_project_revision(self):
        saved, conflict = self.overlapping_posts(('instructions', {'revision': 0, 'text': 'New rules.'}),
                                                 ('budget', {'revision': 0, 'chars': 2000}))
        self.assertEqual((saved[0], conflict[0]), (200, 409))
        state = self.state()
        self.assertEqual((state['revision'], state['instructions'], state['budget']),
                         (1, 'New rules.\n', projects.BUDGET))
        self.assertEqual(self.post('budget', {'revision': 1, 'chars': 2000})[0], 200)

    def test_pin_and_unpin_share_the_project_revision(self):
        (self.home / 'first.md').write_text('First', encoding='utf-8')
        (self.home / 'second.md').write_text('Second', encoding='utf-8')
        self.assertEqual(self.post('pin', {'revision': 0, 'path': '~/first.md', 'mode': 'link'})[0], 200)
        removed, conflict = self.overlapping_posts(('unpin', {'revision': 1, 'name': 'first.md'}),
                                                   ('pin', {'revision': 1, 'path': '~/second.md', 'mode': 'copy'}))
        self.assertEqual((removed[0], conflict[0]), (200, 409))
        state = self.state()
        self.assertEqual((state['revision'], state['pins']), (2, []))

    def test_a_concurrent_seen_request_preserves_the_budget_and_seen_marker(self):
        projects.write_note(PID, 'Example.md', '# Example note\n')
        self.assertTrue(self.state()['notes'][0]['new'])
        saved, seen = self.overlapping_posts(('budget', {'revision': 0, 'chars': 2000}), ('seen', {}))
        self.assertEqual((saved[0], seen[0]), (200, 200))
        state = self.state()
        self.assertEqual((state['revision'], state['budget'], state['notes'][0]['new']), (1, 2000, False))

    def fail_publication(self, name, *, matches=None):
        replace = os.replace

        def replace_with_fault(source, target, *args, **kwargs):
            if target == self.folder / name and (matches is None or matches(source)):
                raise PermissionError('Injected publication failure')
            return replace(source, target, *args, **kwargs)

        return patch.object(os, 'replace', replace_with_fault)

    def assert_instruction_save_can_retry(self, fault=None, rejected_text='Replacement rules.', status=500):
        self.assertEqual(self.post('instructions', {'revision': 0, 'text': 'Original rules.'})[0], 200)
        with self.fail_publication(fault) if fault else nullcontext():
            rejected, _ = self.post('instructions', {'revision': 1, 'text': rejected_text})
        self.assertEqual(rejected, status)
        state = self.state()
        self.assertEqual((state['revision'], state['instructions']), (1, 'Original rules.\n'))
        self.assertIn('\n## Instructions\nOriginal rules.', state['preview'])

        saved, state = self.post('instructions', {'revision': 1, 'text': 'Replacement rules.'})
        self.assertEqual((saved, state['revision'], state['instructions']), (200, 2, 'Replacement rules.\n'))
        self.assertIn('\n## Instructions\nReplacement rules.', state['preview'])

    def test_instructions_publication_failure_preserves_text_and_revision(self):
        self.assert_instruction_save_can_retry(fault='INSTRUCTIONS.md')

    def test_metadata_publication_failure_preserves_text_and_revision(self):
        self.assert_instruction_save_can_retry(fault='project.json')

    def test_an_interrupted_rollback_recovers_the_old_instructions_on_the_next_read(self):
        self.assertEqual(self.post('instructions', {'revision': 0, 'text': 'Original rules.'})[0], 200)
        replace = os.replace

        def fail_metadata_and_rollback(source, target):
            if target == self.folder / 'project.json' or (
                target == self.folder / 'INSTRUCTIONS.md' and source.read_bytes() == b'Original rules.\n'
            ):
                raise PermissionError('Injected publication failure')
            replace(source, target)

        request = {'revision': 1, 'text': 'Replacement rules.'}
        with patch.object(os, 'replace', fail_metadata_and_rollback):
            self.assertEqual(self.post('instructions', request)[0], 500)
            with self.assertRaises(PermissionError):
                projects.state(PID, self.home)

        state = self.state()
        self.assertEqual((state['revision'], state['instructions']), (1, 'Original rules.\n'))
        self.assertEqual(self.post('instructions', request)[0], 200)

    def two_project_panes(self):
        panes = f'$1\t{PID}\t%1\t\n$1\t{PID}\t%2\t\n$2\t{ALIAS}\t%3\t\n'
        return Mock(return_value=SimpleNamespace(returncode=0, stdout=panes))

    def test_bad_records_leave_both_projects_available(self):
        projects.set_instructions(PID, 'Project A rules', 0)
        projects.set_instructions(ALIAS, 'Project B rules', 0)
        target = self.folder / 'INSTRUCTIONS.md'
        journal = self.folder / projects.SETTINGS_JOURNAL
        quarantine = self.folder / '.settings-quarantine'
        original = target.read_bytes()
        change = {'path': target.name, 'previous': [1, 2, 3, 4], 'next': projects._file_id(target)}
        bad_records = (
            ('empty', b''),
            ('revision mismatch', json.dumps(dict(change, revision=7)).encode()),
            ('list', b'[]'),
            ('missing backup', json.dumps(dict(change, revision=4)).encode()),
        )
        run = self.two_project_panes()

        for revision, (kind, record) in enumerate(bad_records, start=1):
            with self.subTest(kind=kind):
                files = {journal.name: record, projects.SETTINGS_NEXT: b'staged bytes\xff'}
                if kind != 'missing backup':
                    files[projects.SETTINGS_PREVIOUS] = b'backup bytes\x00'
                for name, content in files.items():
                    (self.folder / name).write_bytes(content)
                existing = set(quarantine.glob('*'))
                with patch.object(sys, 'stderr', new_callable=io.StringIO) as log:
                    marks = projects.marks(run, self.home)
                self.assertEqual({session: mark['project'] for session, mark in marks.items()},
                                 {'$1': PID, '$2': ALIAS})
                self.assertEqual(self.post('budget', {'revision': revision, 'chars': 2000})[0], 200)
                self.assertIn('Project A rules', projects.render(PID, home=self.home))
                self.assertEqual(target.read_bytes(), original)
                moved, = set(quarantine.iterdir()) - existing
                self.assertEqual({file.name: file.read_bytes() for file in moved.iterdir()}, files)
                for name in files:
                    self.assertFalse((self.folder / name).exists())
                for folder in (quarantine, moved):
                    self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
                line, = log.getvalue().splitlines()
                self.assertTrue(line.startswith(f'tether: project {PID}: quarantined an unreadable settings recovery record ('))
                self.assertTrue(line.endswith(f') in {moved}'))

    def test_marks_skips_a_failed_session_without_retrying_its_other_panes(self):
        projects.set_instructions(PID, 'Project A rules', 0)
        projects.set_instructions(ALIAS, 'Project B rules', 0)
        snapshot = projects._settings_snapshot

        def fail_one(pid, home):
            if pid == PID:
                raise OSError('Injected snapshot failure')
            return snapshot(pid, home)

        with patch.object(projects, '_settings_snapshot', side_effect=fail_one) as read:
            marks = projects.marks(self.two_project_panes(), self.home)
        self.assertEqual({session: mark['project'] for session, mark in marks.items()}, {'$2': ALIAS})
        self.assertEqual([call.args[0] for call in read.call_args_list], [PID, ALIAS])

    def test_marks_keeps_other_sessions_when_a_stack_project_is_unreadable(self):
        stack = 'c1b2c3d4e5f6'
        projects.set_instructions(PID, 'Project A rules', 0)
        projects.set_instructions(ALIAS, 'Project B rules', 0)
        (projects.bundle(stack) / 'project.json').mkdir(parents=True)
        layout = json.dumps([{'id': 'gaaaaaaaa', 'name': 'Docs', 'project': stack}])
        panes = (f'$1\t{PID}\t%1\t{PID}:1+{stack}:1\tgaaaaaaaa\t{layout}\n'
                 f'$1\t{PID}\t%2\t{PID}:0\t\t{layout}\n'
                 f'$2\t{ALIAS}\t%3\t{ALIAS}:0\t\t\n')
        marks = projects.marks(Mock(return_value=SimpleNamespace(returncode=0, stdout=panes)), self.home)
        self.assertEqual({session: (mark['project'], mark['stale']) for session, mark in marks.items()},
                         {'$1': (PID, ['%2']), '$2': (ALIAS, ['%3'])})

    def test_an_oversized_record_is_quarantined_not_read_as_its_first_4096_bytes(self):
        projects.set_instructions(PID, 'Original rules.', 0)
        journal = self.folder / projects.SETTINGS_JOURNAL
        head = json.dumps({'revision': 1, 'path': 'INSTRUCTIONS.md', 'previous': None, 'next': None})
        record = (head[:-1] + ' ' * (4096 - len(head)) + '}').encode() + b'\xff trailing bytes'
        self.assertEqual(json.loads(record[:4096])['revision'], 1)
        journal.write_bytes(record)
        with patch.object(sys, 'stderr', new_callable=io.StringIO):
            self.assertEqual(projects.instructions(PID), 'Original rules.\n')
        kept, = (self.folder / '.settings-quarantine').glob(f'*/{journal.name}')
        self.assertEqual(kept.read_bytes(), record)
        self.assertFalse(journal.exists())

    def test_repeated_bad_records_keep_only_the_three_newest_quarantines(self):
        projects.set_instructions(PID, 'Original rules.', 0)
        journal = self.folder / projects.SETTINGS_JOURNAL
        with patch.object(sys, 'stderr', new_callable=io.StringIO):
            for record in (b'first', b'second', b'third', b'fourth'):
                journal.write_bytes(record)
                self.assertEqual(projects.instructions(PID), 'Original rules.\n')
        kept = (self.folder / '.settings-quarantine').glob(f'*/{journal.name}')
        self.assertEqual(sorted(file.read_bytes() for file in kept), [b'fourth', b'second', b'third'])

    def test_a_nonregular_journal_is_moved_without_following_it(self):
        projects.set_instructions(PID, 'Original rules.', 0)
        journal = self.folder / projects.SETTINGS_JOURNAL
        target = self.folder / 'INSTRUCTIONS.md'
        quarantine = self.folder / '.settings-quarantine'
        with patch.object(sys, 'stderr', new_callable=io.StringIO):
            journal.symlink_to(target)
            self.assertEqual(projects.instructions(PID), 'Original rules.\n')
            moved_link, = quarantine.glob(f'*/{journal.name}')
            self.assertEqual(moved_link.readlink(), target)
            journal.mkdir()
            self.assertEqual(projects.instructions(PID), 'Original rules.\n')
            moved_dir, = (file for file in quarantine.glob(f'*/{journal.name}') if file.is_dir())
            self.assertTrue(moved_dir.is_dir())
            os.mkfifo(journal)
            self.assertEqual(projects.instructions(PID), 'Original rules.\n')
            self.assertTrue(any(stat.S_ISFIFO(file.lstat().st_mode) for file in quarantine.glob(f'*/{journal.name}')))
        self.assertFalse(journal.exists())
        self.assertEqual(target.read_bytes(), b'Original rules.\n')

    def test_journal_open_io_error_still_raises_without_quarantine(self):
        projects.set_instructions(PID, 'Original rules.', 0)
        journal = self.folder / projects.SETTINGS_JOURNAL
        journal.write_bytes(b'')
        open_file = os.open

        def deny_journal(path, *args, **kwargs):
            if path == journal:
                raise PermissionError(errno.EACCES, 'Injected journal open failure', path)
            return open_file(path, *args, **kwargs)

        with patch.object(os, 'open', deny_journal), self.assertRaises(PermissionError):
            projects.instructions(PID)
        self.assertEqual(journal.read_bytes(), b'')
        self.assertFalse((self.folder / '.settings-quarantine').exists())

    def test_failed_quarantine_leaves_files_available_for_a_retry(self):
        projects.set_instructions(PID, 'Original rules.', 0)
        journal = self.folder / projects.SETTINGS_JOURNAL
        previous = self.folder / projects.SETTINGS_PREVIOUS
        journal.write_bytes(b'')
        previous.write_bytes(b'backup')
        replace = os.replace

        def fail_move(source, target):
            if source == journal:
                raise PermissionError('Injected quarantine move failure')
            return replace(source, target)

        with patch.object(os, 'replace', fail_move):
            self.assertEqual(projects.instructions(PID), 'Original rules.\n')
            self.assertEqual(self.post('budget', {'revision': 1, 'chars': 2000})[0], 500)
        self.assertEqual(previous.read_bytes(), b'backup')
        self.assertEqual(journal.read_bytes(), b'')
        self.assertEqual(list((self.folder / '.settings-quarantine').iterdir()), [])
        self.assertEqual(projects.meta(PID)['revision'], 1)

    def test_metadata_failure_on_the_first_instructions_save_leaves_revision_zero(self):
        request = {'revision': 0, 'text': 'First instructions.'}
        with self.fail_publication('project.json'):
            self.assertEqual(self.post('instructions', request)[0], 500)
        state = self.state()
        self.assertEqual((state['revision'], state['instructions']), (0, ''))
        self.assertFalse((self.folder / 'INSTRUCTIONS.md').exists())
        self.assertEqual(self.post('instructions', request)[0], 200)

    def test_archive_name_and_instructions_commit_together(self):
        self.assertEqual(self.post('instructions', {'revision': 0, 'text': 'Original', 'session_name': 'Example'})[0], 200)

        request = {'revision': 1, 'text': 'Replacement', 'session_name': 'Renamed'}
        with self.fail_publication('project.json', matches=lambda source: json.loads(source.read_text())['name'] == 'Renamed'):
            self.assertEqual(self.post('instructions', request)[0], 500)
        state = projects.state(PID, self.home)
        self.assertEqual((state['revision'], state['name'], state['instructions']), (1, 'Example', 'Original\n'))
        saved, state = self.post('instructions', request)
        self.assertEqual((saved, state['revision'], state['name'], state['instructions']), (200, 2, 'Renamed', 'Replacement\n'))

    def test_invalid_instructions_text_preserves_text_and_revision(self):
        self.assert_instruction_save_can_retry(rejected_text='Invalid UTF-8: \ud800', status=400)

    def test_failed_pin_and_unpin_preserve_the_copied_file_and_revision(self):
        original = b'\x00A copied file\xff'
        (self.home / 'first.bin').write_bytes(original)
        (self.home / 'second.bin').write_bytes(b'Second file')
        self.assertEqual(self.post('pin', {'revision': 0, 'path': '~/first.bin', 'mode': 'copy'})[0], 200)
        for route, fields in (('pin', {'revision': 1, 'path': '~/second.bin', 'mode': 'copy'}),
                              ('unpin', {'revision': 1, 'name': 'first.bin'})):
            with self.subTest(route=route), self.fail_publication('project.json'):
                self.assertEqual(self.post(route, fields)[0], 500)
                state = projects.state(PID, self.home)
                self.assertEqual((state['revision'], [pin['name'] for pin in state['pins']]), (1, ['first.bin']))
                self.assertEqual(Path(state['pins'][0]['path']).read_bytes(), original)

        saved, state = self.post('unpin', {'revision': 1, 'name': 'first.bin'})
        self.assertEqual((saved, state['revision'], state['pins']), (200, 2, []))

    def assert_pin_publication_can_retry(self, route, fields, expected_names, *faults):
        for name in ('copy.md', 'link.md', 'next.md'):
            (self.home / name).write_text(f'Contents of {name}', encoding='utf-8')
        self.assertEqual(self.post('pin', {'revision': 0, 'path': '~/copy.md', 'mode': 'copy'})[0], 200)
        self.assertEqual(self.post('pin', {'revision': 1, 'path': '~/link.md', 'mode': 'link'})[0], 200)
        before = self.state()
        request = {'revision': before['revision'], **fields}
        with ExitStack() as injected:
            for fault in faults:
                injected.enter_context(fault)
            rejected, _ = self.post(route, request)

        after = self.state()
        saved, retried = self.post(route, request)
        self.assertEqual((rejected, after['revision'], saved), (500, before['revision'], 200))
        self.assertEqual(after['pins'], before['pins'])
        self.assertEqual(retried['revision'], before['revision'] + 1)
        self.assertEqual({pin['name'] for pin in retried['pins']}, expected_names)

    def test_link_pin_publication_failure_can_retry_at_the_same_revision(self):
        self.assert_pin_publication_can_retry('pin', {'path': '~/next.md', 'mode': 'link'},
                                              {'copy.md', 'link.md', 'next.md'}, self.fail_publication('links.json'))

    def test_link_unpin_publication_failure_can_retry_at_the_same_revision(self):
        self.assert_pin_publication_can_retry('unpin', {'name': 'link.md'}, {'copy.md'},
                                              self.fail_publication('links.json'))

    def test_copy_pin_publication_failure_can_retry_at_the_same_revision(self):
        target = self.folder / 'files' / 'next.md'
        link, open_file = os.link, builtins.open

        def fail_new_link(source, dest, *args, **kwargs):
            if dest == target:
                raise PermissionError('Injected copy publication failure')
            return link(source, dest, *args, **kwargs)

        def fail_new_open(file, mode='r', *args, **kwargs):
            if file == target and 'x' in mode:
                raise PermissionError('Injected copy publication failure')
            return open_file(file, mode, *args, **kwargs)

        # The released store opens the final name directly. B713 publishes a completed file.
        self.assert_pin_publication_can_retry('pin', {'path': '~/next.md', 'mode': 'copy'},
                                              {'copy.md', 'link.md', 'next.md'},
                                              patch.object(os, 'link', fail_new_link),
                                              patch.object(builtins, 'open', fail_new_open))

    def test_copy_unpin_publication_failure_can_retry_at_the_same_revision(self):
        target = self.folder / 'files' / 'copy.md'
        unlink = Path.unlink

        def fail_remove(path, *args, **kwargs):
            if path == target:
                raise PermissionError('Injected copy removal failure')
            return unlink(path, *args, **kwargs)

        self.assert_pin_publication_can_retry('unpin', {'name': 'copy.md'}, {'link.md'},
                                              patch.object(Path, 'unlink', fail_remove))

    def test_unpin_refuses_to_remove_a_file_changed_during_the_save(self):
        (self.home / 'copy.md').write_bytes(b'Original bytes')
        self.assertEqual(self.post('pin', {'revision': 0, 'path': '~/copy.md', 'mode': 'copy'})[0], 200)
        copy = self.folder / 'files' / 'copy.md'
        edited = b'Independent edit to the pinned copy'
        checkpoints = {self.folder / name for name in ('.settings-undo.json', 'project.json')}
        replace = os.replace

        def edit_after_record(source, target, *args, **kwargs):
            result = replace(source, target, *args, **kwargs)
            if target in checkpoints:
                # The released store publishes metadata first. B713 publishes its recovery record first.
                copy.write_bytes(edited)
                checkpoints.clear()
            return result

        with patch.object(os, 'replace', edit_after_record):
            status, _ = self.post('unpin', {'revision': 1, 'name': 'copy.md'})
        state = self.state()
        retained = copy.read_bytes() if copy.exists() else None
        self.assertEqual((status, state['revision'], retained), (409, 1, edited))
        self.assertEqual([pin['name'] for pin in state['pins']], ['copy.md'])

    def test_archive_waits_for_an_in_progress_save(self):
        self.assertEqual(self.post('instructions', {'revision': 0, 'text': 'Original rules.'})[0], 200)
        saved, _ = self.overlap(lambda: self.post('instructions', {'revision': 1, 'text': 'Replacement rules.'}),
                                lambda: projects.archive(PID))
        self.assertEqual(saved[0], 200, saved[1])
        self.assertFalse(self.folder.exists())
        self.assertTrue(projects.unarchive(PID))
        state = self.state()
        self.assertEqual((state['revision'], state['instructions']), (2, 'Replacement rules.\n'))

    def test_unarchive_waits_for_a_save_creating_the_bundle(self):
        self.assertEqual(self.post('instructions', {'revision': 0, 'text': 'Archived rules.'})[0], 200)
        projects.archive(PID)
        saved, restored = self.overlap(lambda: self.post('budget', {'revision': 0, 'chars': 2000}),
                                       lambda: projects.unarchive(PID), creating_bundle=True)
        self.assertEqual((saved[0], restored), (200, False))
        state = self.state()
        self.assertEqual((state['revision'], state['budget'], state['instructions']), (1, 2000, ''))

    def exit_after_publication(self, name, method, *args):
        writer = '''
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

import paths
import projects

paths.TETHER = Path(sys.argv[1])
pid = sys.argv[2]
folder = projects.bundle(pid)
publication = folder / sys.argv[3]
replace = os.replace

def exit_after_publication(source, target, *args, **kwargs):
    replace(source, target, *args, **kwargs)
    if target == publication:
        os._exit(17)

with patch.object(os, 'replace', exit_after_publication):
    getattr(projects, sys.argv[4])(pid, *json.loads(sys.argv[5]))
'''
        crashed = subprocess.run([sys.executable, '-c', writer, str(paths.TETHER), PID, name, method, json.dumps(args)],
                                 cwd=Path(projects.__file__).resolve().parent, capture_output=True, text=True, timeout=WAIT)
        self.assertEqual(crashed.returncode, 17, crashed.stderr)

    def test_a_process_exit_during_an_instructions_save_recovers_a_whole_revision(self):
        self.assertEqual(self.post('instructions', {'revision': 0, 'text': 'Original rules.'})[0], 200)
        self.exit_after_publication('INSTRUCTIONS.md', 'set_instructions', 'Replacement rules.', 1)

        preview = projects.render(PID, home=self.home)
        state = self.state()
        self.assertEqual((state['revision'], state['instructions']), (1, 'Original rules.\n'))
        self.assertIn('\n## Instructions\nOriginal rules.\n', preview)
        self.assertIn('\n## Instructions\nOriginal rules.\n', state['preview'])
        saved, retried = self.post('instructions', {'revision': 1, 'text': 'Rules after recovery.'})
        self.assertEqual((saved, retried['revision'], retried['instructions']), (200, 2, 'Rules after recovery.\n'))

    def test_a_process_exit_after_commit_preserves_the_committed_instructions(self):
        self.assertEqual(self.post('instructions', {'revision': 0, 'text': 'Original rules.'})[0], 200)
        self.exit_after_publication('project.json', 'set_instructions', 'Replacement rules.', 1)

        state = self.state()
        self.assertEqual((state['revision'], state['instructions']), (2, 'Replacement rules.\n'))
        self.assertIn('\n## Instructions\nReplacement rules.\n', state['preview'])
        saved, retried = self.post('budget', {'revision': 2, 'chars': 2000})
        self.assertEqual((saved, retried['revision'], retried['instructions']), (200, 3, 'Replacement rules.\n'))

    def test_a_process_exit_after_link_publication_restores_the_original_links(self):
        (self.home / 'first.md').write_text('First link', encoding='utf-8')
        (self.home / 'second.md').write_text('Second link', encoding='utf-8')
        self.assertEqual(self.post('pin', {'revision': 0, 'path': '~/first.md', 'mode': 'link'})[0], 200)
        before = self.state()
        self.exit_after_publication('links.json', 'pin', '~/second.md', 'link', 1, str(self.home))

        state = self.state()
        self.assertEqual((state['revision'], state['pins']), (1, before['pins']))
        saved, retried = self.post('pin', {'revision': 1, 'path': '~/second.md', 'mode': 'link'})
        self.assertEqual((saved, retried['revision']), (200, 2))
        self.assertEqual({pin['name'] for pin in retried['pins']}, {'first.md', 'second.md'})

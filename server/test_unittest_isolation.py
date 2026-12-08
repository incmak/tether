"""Check that standalone unittest modules isolate their fixtures from the account home."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import ast
import json
import os
import shutil
import threading
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_tmux_isolation import PrivateTmux
import unittest_environment


ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_IMPORT = 'import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)'
STANDALONE_MODULES = (
    ('server', 'test_claude_usage'),
    ('server', 'test_media_files'),
    ('scripts', 'test_deploy_ui'),
)
LOADER_DRIVER = """
import json
import os
import sys
import tempfile
import unittest

suite = unittest.defaultTestLoader.loadTestsFromName(sys.argv[1])
print(json.dumps({'HOME': os.environ['HOME'], 'TMPDIR': os.environ['TMPDIR'],
                  'tempfile.gettempdir()': tempfile.gettempdir()}), flush=True)
result = unittest.TextTestRunner(verbosity=0).run(suite)
sys.exit(not result.wasSuccessful())
"""


class UnittestIsolationTest(unittest.TestCase):
    def test_bootstrap_is_first_in_every_test_module(self):
        expected = ast.dump(ast.parse(BOOTSTRAP_IMPORT).body[0])
        for folder in ('server', 'scripts'):
            for path in sorted((ROOT / folder).glob('test_*.py')):
                with self.subTest(path=path.relative_to(ROOT)):
                    tree = ast.parse(path.read_bytes(), filename=str(path))
                    index = int(ast.get_docstring(tree) is not None)
                    while index < len(tree.body):
                        node = tree.body[index]
                        if not isinstance(node, ast.ImportFrom) or node.module != '__future__':
                            break
                        index += 1
                    first = ast.dump(tree.body[index]) if index < len(tree.body) else None
                    self.assertEqual(first, expected, f'{path.relative_to(ROOT)}: add {BOOTSTRAP_IMPORT}')

    def run_with_fake_home(self, folder, *args):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            tmp = home / 'tmp'
            tmp.mkdir()
            result = subprocess.run(
                [sys.executable, *args], cwd=ROOT / folder,
                env={'PATH': os.environ['PATH'], 'HOME': str(home), 'TMPDIR': str(tmp)},
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(sorted(home.iterdir()), [tmp])
            self.assertEqual(list(tmp.iterdir()), [])
            return home, result.stdout

    def test_standalone_runs_leave_account_home_empty(self):
        for folder, module in STANDALONE_MODULES:
            with self.subTest(folder=folder, module=module):
                self.run_with_fake_home(folder, '-m', 'unittest', '-q', module)

    def test_loader_isolates_before_tests_run(self):
        for folder, module in STANDALONE_MODULES:
            with self.subTest(folder=folder, module=module):
                home, stdout = self.run_with_fake_home(folder, '-c', LOADER_DRIVER, module)
                paths = json.loads(stdout.splitlines()[0])
                inside_home = {name: path for name, path in paths.items()
                               if Path(path).resolve().is_relative_to(home)}
                self.assertEqual(inside_home, {}, 'Paths under the fake home before tests ran')


class AccountHomeGuardTest(unittest.TestCase):
    """B1202: a live probe gave Claude the real HOME and the test XDG_DATA_HOME, and Claude relinked ~/.local/bin/claude."""

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = str(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.bin = self.home / '.local/bin'
        self.bin.mkdir(parents=True)
        os.symlink(self.home / '.local/share/claude/versions/2.1.339', self.bin / 'claude')
        (self.home / '.zshrc').write_text('export EDITOR=vi\n')

    def test_a_child_given_another_home_keeps_no_test_data_folder(self):
        for kind in ('CONFIG', 'CACHE', 'DATA', 'STATE'):
            self.assertNotIn(f'XDG_{kind}_HOME', os.environ)
        private = PrivateTmux(self.root, {'HOME': str(self.home)})
        isolated = str(Path(os.environ['TETHER_HOME']).parent)
        self.assertEqual({key: value for key, value in private.env.items()
                          if key.startswith('XDG_') and isolated in value}, {})

    def run_case(self, write):
        class Case(unittest.TestCase):
            def test_write(case):
                write()
        result = unittest.TestResult()
        unittest_environment.guarded(unittest.TestCase.run, self.home, self.root)(Case('test_write'), result)
        return result

    def test_a_relinked_launcher_fails_the_test_with_the_fix(self):
        original = os.readlink(self.bin / 'claude')
        leaked = str(Path(self.root, 'home', '.local/share/claude/versions/2.1.339'))

        def relink():
            os.symlink(leaked, self.bin / 'claude.new')
            os.replace(self.bin / 'claude.new', self.bin / 'claude')
        result = self.run_case(relink)
        self.assertEqual(len(result.failures), 1)
        self.assertIn('B1202', result.failures[0][1])
        self.assertIn(f'fix: ln -sfn {original} {self.bin / "claude"}', result.failures[0][1])
        self.assertEqual(os.readlink(self.bin / 'claude'), leaked)  # never rewritten: an update could race a repair

    def test_a_new_link_and_a_shell_line_into_the_test_folder_fail_the_test(self):
        def install():
            os.symlink(f'{self.root}/bin/codex', self.bin / 'codex')
            with open(self.home / '.zshrc', 'a') as stream:
                stream.write(f'export PATH="{self.root}/bin:$PATH"\n')
        result = self.run_case(install)
        self.assertEqual(len(result.failures), 1)
        message = result.failures[0][1]
        self.assertIn(str(self.bin / 'codex'), message)
        self.assertIn(str(self.home / '.zshrc'), message)

    def test_any_shell_file_change_and_a_link_out_of_the_home_fail_the_test(self):
        def write():
            with open(self.home / '.zshrc', 'a') as stream:
                stream.write('alias ll="ls -l"\n')
            os.symlink('/opt/tool/bin/tool', self.bin / 'tool')
        result = self.run_case(write)
        self.assertEqual(len(result.failures), 1)
        message = result.failures[0][1]
        self.assertIn(str(self.home / '.zshrc'), message)
        self.assertIn(str(self.bin / 'tool'), message)

    def test_an_agent_update_outside_the_test_folder_passes(self):
        def update():
            os.symlink(self.home / '.local/share/claude/versions/2.1.340', self.bin / 'claude.new')
            os.replace(self.bin / 'claude.new', self.bin / 'claude')
        result = self.run_case(update)
        self.assertEqual((result.failures, result.errors), ([], []))

    def test_an_overwritten_regular_launcher_fails_the_test(self):
        (self.bin / 'agy').write_text('#!/bin/sh\nexec real-agy "$@"\n')
        result = self.run_case(lambda: (self.bin / 'agy').write_text('#!/bin/sh\nexec test-agy "$@"\n'))
        self.assertEqual(len(result.failures), 1)
        self.assertIn(str(self.bin / 'agy'), result.failures[0][1])

    def test_an_in_process_write_into_the_account_home_is_refused(self):
        self.assertIsNotNone(unittest_environment._write_guard, 'isolate() did not install the write hook')
        config = self.home / '.config'
        config.mkdir()
        (Path(self.root) / 'into-home').symlink_to(config)
        writes = {
            'open': lambda: open(config / 'app.json', 'w'),
            'Path.write_text': lambda: (config / 'app.json').write_text('{}'),
            'os.open': lambda: os.open(config / 'app.json', os.O_WRONLY | os.O_CREAT),
            'mkdir': lambda: (config / 'app').mkdir(),
            'os.replace': lambda: os.replace(Path(self.root) / 'x', config / 'x'),
            'os.symlink': lambda: os.symlink('/bin/true', self.bin / 'tool'),
            'os.remove': lambda: os.remove(self.home / '.zshrc'),
            'os.utime': lambda: os.utime(self.home / '.zshrc'),
            'os.chmod': lambda: os.chmod(self.home / '.zshrc', 0o600),
            'shutil.copyfile': lambda: shutil.copyfile(self.home / '.zshrc', config / 'zshrc'),
            'link in the test folder': lambda: open(Path(self.root) / 'into-home' / 'app.json', 'w'),
            'relative path': lambda: open('.config/app.json', 'w'),
            'dir_fd': lambda: os.open('app.json', os.O_WRONLY | os.O_CREAT, dir_fd=folder),
        }
        folder = os.open(config, os.O_RDONLY)
        self.addCleanup(os.close, folder)
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.home)
        with mock.patch.object(unittest_environment, '_write_guard', (str(self.home), self.root)):
            for name, write in writes.items():
                with self.subTest(name), self.assertRaisesRegex(PermissionError, 'B1202'):
                    write()
            with open(self.home / '.zshrc') as stream:  # reads pass
                stream.read()
            (Path(self.root) / 'ok').write_text('ok')  # the test folder passes
            (Path(self.root) / 'link-to-zshrc').symlink_to(self.home / '.zshrc')
            os.remove(Path(self.root) / 'link-to-zshrc')  # removes the link in the test folder, not its target
            with self.assertRaisesRegex(PermissionError, 'B1202'):
                open(Path(self.root) / 'into-home' / '..' / '.zshrc', 'a')
            with self.assertRaisesRegex(PermissionError, 'B1202'):
                os.remove(os.path.join(self.root, 'into-home', '..', '.zshrc'))
            inside = os.open(self.root, os.O_RDONLY)
            self.addCleanup(os.close, inside)
            os.close(os.open('ok.lock', os.O_WRONLY | os.O_CREAT, dir_fd=inside))  # cwd is the home: dir_fd wins
        self.assertEqual(sorted(path.name for path in config.iterdir()), [])
        self.assertEqual((self.home / '.zshrc').read_text(), 'export EDITOR=vi\n')

    def test_each_test_that_leaks_fails(self):
        leaked = str(Path(self.root, 'home', '.local/share/claude/versions/2.1.339'))
        original = os.readlink(self.bin / 'claude')

        def relink():
            os.symlink(leaked, self.bin / 'claude.new')
            os.replace(self.bin / 'claude.new', self.bin / 'claude')
        for _ in range(2):
            os.symlink(original, self.bin / 'claude.new')
            os.replace(self.bin / 'claude.new', self.bin / 'claude')
            self.assertEqual(len(self.run_case(relink).failures), 1)

    def test_a_write_from_tear_down_class_fails_the_run(self):
        line = f'export PATH="{self.root}/bin:$PATH"\n'
        zshrc = self.home / '.zshrc'

        class Case(unittest.TestCase):
            @classmethod
            def tearDownClass(cls):
                with open(zshrc, 'a') as stream:
                    stream.write(line)

            def test_nothing(case):
                pass
        result = unittest.TestResult()
        suite = unittest.TestSuite([unittest.TestSuite([Case('test_nothing')])])
        unittest_environment.guarded_suite(unittest.TestSuite.run, self.home, self.root)(suite, result)
        self.assertFalse(result.wasSuccessful())
        self.assertEqual(len(result.errors), 1)
        self.assertIn(str(zshrc), result.errors[0][1])

    def test_a_new_named_pipe_does_not_block_the_guard(self):
        done = threading.Event()
        outcome = []

        def run():
            outcome.append(self.run_case(lambda: os.mkfifo(self.bin / 'pipe')))
            done.set()
        threading.Thread(target=run, daemon=True).start()
        self.assertTrue(done.wait(10), 'the guard opened the pipe and blocked')
        self.assertEqual(len(outcome[0].failures), 1)  # a new entry in ~/.local/bin is a change

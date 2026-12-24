"""Per-session auto-trust for Tether-created worktrees in Antigravity (B1428)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import io
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

import agent_tabs
import agy_vertex
import antigravity_provider
import antigravity_trust
import delegate
import paths
import server
import terminal_input
import worktrees

FAKE_KEY = 'A' * 30


def _git(folder, *args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
               GIT_TERMINAL_PROMPT='0', LC_ALL='C')
    for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE'):
        env.pop(key, None)
    return subprocess.run(['git', '-C', str(folder), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, check=True, env=env, timeout=15).stdout.strip()


def _parse_single_settings(command):
    """Parse shlex tokens of a shell launch command and assert at most one --settings flag."""
    tokens = shlex.split(command)
    found = []
    for idx, tok in enumerate(tokens):
        if tok == '--settings':
            found.append(json.loads(tokens[idx + 1]))
        elif tok.startswith('--settings='):
            found.append(json.loads(tok.split('=', 1)[1]))
    return found


class AgySessionTrustCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'home'
        self.vertex_home = self.root / 'vertex-home'
        self.home.mkdir()
        self.vertex_home.mkdir()
        self.agy_dir = self.home / '.gemini' / 'antigravity-cli'
        self.vertex_agy_dir = self.vertex_home / '.gemini' / 'antigravity-cli'
        self.projects_dir = self.home / '.gemini' / 'config' / 'projects'
        self.vertex_projects_dir = self.vertex_home / '.gemini' / 'config' / 'projects'
        self.settings = self.agy_dir / 'settings.json'
        self.vertex_settings = self.vertex_agy_dir / 'settings.json'
        self.enterContext(mock.patch.object(paths, 'HOME', self.home))
        self.enterContext(mock.patch.object(antigravity_provider, 'VERTEX_HOME', self.vertex_home))
        self.repo = self.root / 'apps' / 'demo'
        self.base = self.root / 'apps' / 'demo-wt'
        self.repo.parent.mkdir(parents=True)
        _git(self.root, 'init', '-b', 'main', str(self.repo))
        _git(self.repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
             'commit', '--allow-empty', '-m', 'Initial')

    def write_settings(self, content, *, target=None, mode=0o600):
        file = target or self.settings
        file.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, (bytes, bytearray)):
            file.write_bytes(content)
        elif isinstance(content, str):
            file.write_text(content, encoding='utf-8')
        else:
            file.write_text(json.dumps(content, indent=2) + '\n', encoding='utf-8')
        file.chmod(mode)
        return file

    def write_project(self, name, content, *, directory=None, mode=0o600):
        folder = directory or self.projects_dir
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / name
        if isinstance(content, (bytes, bytearray)):
            file.write_bytes(content)
        elif isinstance(content, str):
            file.write_text(content, encoding='utf-8')
        else:
            file.write_text(json.dumps(content, indent=2) + '\n', encoding='utf-8')
        file.chmod(mode)
        return file

    def make_wt(self, branch='feature/one'):
        made = worktrees.create(str(self.repo), branch)
        self.addCleanup(made.close)
        return made


class SessionTrustGuardTests(AgySessionTrustCase):
    def test_returns_session_trust_for_trusted_main_and_never_writes_settings_json(self):
        made = self.make_wt('feature/trusted')
        wt = Path(made['path']).resolve()
        raw = (
            '{\n'
            '  "model": "gemini-4-neon",\n'
            '  "tiny": 1e-400,\n'
            '  "big": 9007199254740993.0,\n'
            f'  "trustedWorkspaces": ["/srv/stale/gone", "{self.repo}"]\n'
            '}\n'
        )
        self.write_settings(raw, mode=0o640)
        before_stat = self.settings.stat()
        before_entries = sorted(p.name for p in self.agy_dir.iterdir())

        result = antigravity_trust.session_settings(made)

        self.assertEqual(result, {'trustedWorkspaces': [str(wt)]})
        self.assertEqual(self.settings.read_text(encoding='utf-8'), raw)
        self.assertEqual(self.settings.stat().st_mtime_ns, before_stat.st_mtime_ns)
        self.assertEqual(sorted(p.name for p in self.agy_dir.iterdir()), before_entries)

    def test_refuses_without_held_fd_or_when_identity_changes_before_or_after_settings_read(self):
        self.write_settings({'trustedWorkspaces': [str(self.repo)]})

        # 1. Plain path or plain dict without open dir_fd / identity is refused.
        made = self.make_wt('feature/no-fd')
        self.assertEqual(antigravity_trust.session_settings(made['path']), {})
        self.assertEqual(antigravity_trust.session_settings({'branch': made['branch'], 'path': made['path'], 'deps': []}), {})

        # 2. Replacing worktree dir AFTER create() and BEFORE session_settings() is refused.
        wt_path = Path(made['path'])
        moved = self.root / 'moved-wt'
        wt_path.rename(moved)
        wt_path.mkdir()
        (wt_path / '.git').write_text((moved / '.git').read_text(encoding='utf-8'), encoding='utf-8')
        self.assertEqual(antigravity_trust.session_settings(made), {})
        shutil.rmtree(wt_path)
        shutil.rmtree(moved)

        # 3. Replacing worktree dir DURING _main_is_trusted (AFTER initial verify, BEFORE final re-check) is refused.
        made2 = self.make_wt('feature/swap-during-read')
        wt2 = Path(made2['path'])
        moved2 = self.root / 'moved-wt-2'
        swapped = [False]
        original_check = antigravity_trust._main_is_trusted

        def read_then_swap(home, main_real):
            ok = original_check(home, main_real)
            if not swapped[0]:
                swapped[0] = True
                wt2.rename(moved2)
                wt2.mkdir()
                (wt2 / '.git').write_text((moved2 / '.git').read_text(encoding='utf-8'), encoding='utf-8')
            return ok

        with mock.patch.object(antigravity_trust, '_main_is_trusted', side_effect=read_then_swap):
            self.assertEqual(antigravity_trust.session_settings(made2), {})
        self.assertTrue(swapped[0])

        # 4. Expected branch or expected main mismatch is refused.
        made3 = self.make_wt('feature/branch-check')
        self.assertEqual(antigravity_trust.session_settings(made3, expected_branch='feature/other'), {})
        self.assertEqual(antigravity_trust.session_settings(made3, expected_main=str(self.root / 'other')), {})
        self.assertEqual(antigravity_trust.session_settings(made3), {'trustedWorkspaces': [str(Path(made3['path']).resolve())]})

        # 5. worktrees.keeping() closes made.dir_fd on normal exit and on exception.
        made4 = worktrees.create(str(self.repo), 'feature/close-fd')
        fd4 = made4.dir_fd
        self.assertIsInstance(fd4, int)
        with worktrees.keeping(made4):
            self.assertEqual(made4.dir_fd, fd4)
        self.assertIsNone(made4.dir_fd)
        with self.assertRaises(OSError):
            os.fstat(fd4)

        made5 = worktrees.create(str(self.repo), 'feature/close-fd-err')
        fd5 = made5.dir_fd
        with self.assertRaises(RuntimeError):
            with worktrees.keeping(made5):
                raise ValueError('boom')
        # 6. Creation boundary (Finding 1): atomic mkdir refuses a pre-existing empty folder
        #    even if it appears AFTER os.path.lexists(), and replacement DURING git worktree add
        #    clears dir_fd/identity so session_settings refuses trust.
        raced_empty = self.base / 'feature-raced-empty'
        orig_lexists = os.path.lexists

        def create_after_lexists(p):
            res = orig_lexists(p)
            if Path(p) == raced_empty and not res:
                raced_empty.parent.mkdir(parents=True, exist_ok=True)
                raced_empty.mkdir()
            return res

        with mock.patch.object(worktrees.os.path, 'lexists', side_effect=create_after_lexists):
            with self.assertRaisesRegex(ValueError, 'already exists'):
                worktrees.create(str(self.repo), 'feature/raced-empty')
        self.assertEqual(list(raced_empty.iterdir()), [])
        raced_empty.rmdir()

        swapped_during_git = self.base / 'feature-swap-git'
        moved_git = self.root / 'moved-during-git'
        orig_git = worktrees._git

        def git_then_swap(folder, *args, **kwargs):
            res = orig_git(folder, *args, **kwargs)
            if args and args[0] == 'worktree' and args[1] == 'add':
                swapped_during_git.rename(moved_git)
                swapped_during_git.mkdir()
                (swapped_during_git / '.git').write_text((moved_git / '.git').read_text(encoding='utf-8'), encoding='utf-8')
            return res

        with mock.patch.object(worktrees, '_git', side_effect=git_then_swap):
            made_swapped = worktrees.create(str(self.repo), 'feature/swap-git')
        self.addCleanup(made_swapped.close)
        self.assertIsNone(made_swapped.dir_fd)
        self.assertIsNone(made_swapped.identity)
        self.assertEqual(antigravity_trust.session_settings(made_swapped), {})
        shutil.rmtree(swapped_during_git)
        shutil.rmtree(moved_git)

    def test_refuses_invalid_symbolic_head_and_missing_git_directory_components(self):
        self.write_settings({'trustedWorkspaces': [str(self.repo)]})
        made = self.make_wt('feature/head-check')
        wt = Path(made['path'])
        git_dir = Path((wt / '.git').read_text(encoding='utf-8')[len('gitdir: '):].strip())
        common = self.repo / '.git'

        # Invalid symbolic HEAD forms (r3 Finding 1: Git 2.43.0 path.c:662-677 + check_refname_format).
        bad_heads = [
            'ref: main\n',
            'ref: bogus/name\n',
            'ref: refs/\n',
            'ref: refs/heads/\n',
            'ref: refs/heads/a..b\n',
            'ref: refs/heads/.hidden\n',
            'ref: refs/heads/foo.lock\n',
            'ref: refs/heads/bad name\n',
            'ref: refs/heads/a@{b}\n',
            'ref: refs/heads/trailing.\n',
            'ref: refs/heads/@\n',
            'ref: refs//heads/main\n',
            'not-an-oid\n',
            '1234567890abcdef\n',
        ]
        main_head = common / 'HEAD'
        orig_main_head = main_head.read_bytes()
        for bad in bad_heads:
            with self.subTest(main_head=bad):
                main_head.write_text(bad, encoding='utf-8')
                self.assertEqual(antigravity_trust.session_settings(made), {})
        # Detached valid 40-char OID on main HEAD is accepted.
        main_head.write_text('a' * 40 + '\n', encoding='utf-8')
        self.assertEqual(antigravity_trust.session_settings(made), {'trustedWorkspaces': [str(wt.resolve())]})
        main_head.write_bytes(orig_main_head)

        # Invalid/missing/symlinked worktree HEAD.
        wt_head = git_dir / 'HEAD'
        orig_wt_head = wt_head.read_bytes()
        for bad in ('ref: main\n', 'ref: bogus/name\n', 'ref: refs/heads/other\n', 'not-valid\n'):
            with self.subTest(wt_head=bad):
                wt_head.write_text(bad, encoding='utf-8')
                self.assertEqual(antigravity_trust.session_settings(made), {})
        wt_head.unlink()
        self.assertEqual(antigravity_trust.session_settings(made), {})
        wt_head_target = self.root / 'wt-head-target'
        wt_head_target.write_bytes(orig_wt_head)
        wt_head.symlink_to(wt_head_target)
        self.assertEqual(antigravity_trust.session_settings(made), {})
        wt_head.unlink()
        wt_head.write_bytes(orig_wt_head)

        # Missing, symlinked, or non-directory common objects/ and refs/.
        for name in ('objects', 'refs'):
            folder = common / name
            saved = self.root / f'saved-{name}'
            folder.rename(saved)
            try:
                self.assertEqual(antigravity_trust.session_settings(made), {}, f'missing {name}')
                folder.symlink_to(saved)
                self.assertEqual(antigravity_trust.session_settings(made), {}, f'symlinked {name}')
                folder.unlink()
                folder.write_text('file\n', encoding='utf-8')
                self.assertEqual(antigravity_trust.session_settings(made), {}, f'file {name}')
                folder.unlink()
            finally:
                saved.rename(folder)

        self.assertEqual(antigravity_trust.session_settings(made), {'trustedWorkspaces': [str(wt.resolve())]})

    def test_refuses_malformed_git_metadata_and_unnormalized_bad_components(self):
        self.write_settings({'trustedWorkspaces': [str(self.repo)]})
        made = self.make_wt('feature/git-meta')
        wt = Path(made['path'])
        orig_dot_git = (wt / '.git').read_text(encoding='utf-8')
        git_dir = Path(orig_dot_git[len('gitdir: '):].strip())
        orig_back = (git_dir / 'gitdir').read_text(encoding='utf-8')
        orig_common = (git_dir / 'commondir').read_text(encoding='utf-8')

        (self.repo / '.git' / 'linkdir').symlink_to(self.repo / '.git' / 'worktrees')

        for content in (
            f'gitdir:{git_dir}\n',
            f'  gitdir: {git_dir}\n',
            f'gitdir: {git_dir}\nextra\n',
            f'gitdir: {git_dir}/\n',
            f'gitdir: {self.repo}/.git/missing/../worktrees/{git_dir.name}\n',
            f'gitdir: {self.repo}/.git/linkdir/../worktrees/{git_dir.name}\n',
        ):
            with self.subTest(dot_git=content):
                (wt / '.git').write_text(content, encoding='utf-8')
                self.assertEqual(antigravity_trust.session_settings(made), {})
        (wt / '.git').write_text(orig_dot_git, encoding='utf-8')

        # Relative gitdir back-pointer pointing to the exact real <wt>/.git must be refused (Git 2.43.0 worktree.c:297-306).
        rel_back = os.path.relpath(wt / '.git', git_dir)
        self.assertFalse(rel_back.startswith('/'))
        for content in (
            f'{rel_back}\n',
            f'{wt}/.git/\n',
            f'{wt}/missing/../.git\n',
            f'{self.base}/missing/../{wt.name}/.git\n',
            f'{wt}/.git\nextra\n',
        ):
            with self.subTest(gitdir_back=content):
                (git_dir / 'gitdir').write_text(content, encoding='utf-8')
                self.assertEqual(antigravity_trust.session_settings(made), {})
        (git_dir / 'gitdir').write_text(orig_back, encoding='utf-8')

        for content in ('../../missing/..\n', '../../linkdir/..\n', '../..\nextra\n', '../..//\n'):
            with self.subTest(commondir=content):
                (git_dir / 'commondir').write_text(content, encoding='utf-8')
                self.assertEqual(antigravity_trust.session_settings(made), {})
        (git_dir / 'commondir').write_text(orig_common, encoding='utf-8')

        self.assertEqual(antigravity_trust.session_settings(made), {'trustedWorkspaces': [str(wt.resolve())]})

    def test_refuses_parent_child_sibling_missing_and_non_list_trusted_workspaces(self):
        made = self.make_wt('feature/ancestor')
        child = self.repo / 'sub'
        child.mkdir()
        sibling = self.root / 'apps' / 'other'
        sibling.mkdir()
        repo_link = self.root / 'apps' / 'demo-link'
        repo_link.symlink_to(self.repo)
        for payload in (
            {'trustedWorkspaces': [str(self.repo.parent)]},
            {'trustedWorkspaces': [str(self.root)]},
            {'trustedWorkspaces': [str(child)]},
            {'trustedWorkspaces': [str(sibling)]},
            {'trustedWorkspaces': [str(repo_link)]},
            {'trustedWorkspaces': [f'{self.repo}/']},
            {'trustedWorkspaces': [f'{self.repo.parent}/../apps/{self.repo.name}']},
            {'trustedWorkspaces': []},
            {'model': 'x'},
            {'trustedWorkspaces': str(self.repo)},
            {'trustedWorkspaces': {str(self.repo): True}},
            {'trustedWorkspaces': None},
        ):
            with self.subTest(payload=payload):
                self.write_settings(payload)
                self.assertEqual(antigravity_trust.session_settings(made), {})

        # Missing settings.json -> {}
        self.settings.unlink()
        self.assertEqual(antigravity_trust.session_settings(made), {})

    def test_refuses_symlinks_on_wt_base_worktree_git_files_and_non_linked_folders(self):
        self.write_settings({'trustedWorkspaces': [str(self.repo)]})

        # 1. Symlinked <main>-wt base
        real_base = self.root / 'elsewhere-wt'
        real_base.mkdir()
        self.base.symlink_to(real_base)
        made_linked_base = self.make_wt('feature/base-link')
        self.assertIsNone(made_linked_base.dir_fd)
        self.assertEqual(antigravity_trust.session_settings(made_linked_base), {})
        _git(self.repo, 'worktree', 'remove', '--force', made_linked_base['path'])
        self.base.unlink()

        # 2. Symlinked worktree path and symlinked <wt>/.git
        made = self.make_wt('feature/real')
        wt = Path(made['path'])
        wt_link = self.base / 'alias-wt'
        wt_link.symlink_to(wt)
        self.assertEqual(antigravity_trust.session_settings(
            str(wt_link), dir_fd=made.dir_fd, identity=made.identity,
            expected_main=made.main, expected_branch=made['branch']), {})

        dot_git_target = self.root / 'dot-git-file'
        dot_git_target.write_text((wt / '.git').read_text(encoding='utf-8'), encoding='utf-8')
        (wt / '.git').unlink()
        (wt / '.git').symlink_to(dot_git_target)
        self.assertEqual(antigravity_trust.session_settings(made), {})

        # 3. Non-linked folders, submodule, separate-git-dir, FIFO at .git
        def try_dir(folder):
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                st = os.fstat(fd)
                return antigravity_trust.session_settings(str(folder), dir_fd=fd, identity=(st.st_dev, st.st_ino))
            finally:
                os.close(fd)

        plain = self.base / 'plain'
        plain.mkdir()
        self.assertEqual(try_dir(plain), {})
        self.assertEqual(try_dir(self.repo), {})

        outside = self.root / 'outside-wt'
        _git(self.repo, 'worktree', 'add', '-b', 'outside', str(outside))
        self.assertEqual(try_dir(outside), {})

        sub_dir = self.base / 'submod'
        sub_dir.mkdir()
        mod_git = self.repo / '.git' / 'modules' / 'submod'
        mod_git.mkdir(parents=True)
        (mod_git / 'HEAD').write_text('ref: refs/heads/main\n', encoding='utf-8')
        (sub_dir / '.git').write_text(f'gitdir: {mod_git}\n', encoding='utf-8')
        self.assertEqual(try_dir(sub_dir), {})

        sep_git = self.root / 'separate.git'
        sep_repo = self.root / 'apps' / 'sep'
        _git(self.root, 'init', '-b', 'main', f'--separate-git-dir={sep_git}', str(sep_repo))
        _git(sep_repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
             'commit', '--allow-empty', '-m', 'Initial')
        sep_made = worktrees.create(str(sep_repo), 'feature/sep')
        self.addCleanup(sep_made.close)
        self.write_settings({'trustedWorkspaces': [str(sep_repo.resolve()), str(self.repo)]})
        self.assertEqual(antigravity_trust.session_settings(sep_made), {})

        fifo_wt = self.base / 'fifo-wt'
        fifo_wt.mkdir()
        os.mkfifo(fifo_wt / '.git')
        self.assertEqual(try_dir(fifo_wt), {})

    def test_refuses_symlinks_hardlinks_non_regular_duplicate_keys_non_finite_and_deep_json(self):
        made = self.make_wt('feature/settings-guards')
        real_store = self.root / 'redirected'
        real_agy = real_store / '.gemini' / 'antigravity-cli'
        real_agy.mkdir(parents=True)
        target_settings = real_agy / 'settings.json'
        target_settings.write_text(json.dumps({'trustedWorkspaces': [str(self.repo)]}), encoding='utf-8')

        # Symlinks at every home/settings level
        link_home = self.root / 'home-link'
        link_home.symlink_to(real_store)
        self.assertEqual(antigravity_trust.session_settings(made, home=link_home), {})

        nested_home = link_home / 'nested'
        (real_store / 'nested' / '.gemini' / 'antigravity-cli').mkdir(parents=True)
        (real_store / 'nested' / '.gemini' / 'antigravity-cli' / 'settings.json').write_text(
            json.dumps({'trustedWorkspaces': [str(self.repo)]}), encoding='utf-8')
        self.assertEqual(antigravity_trust.session_settings(made, home=nested_home), {})

        home_gem = self.root / 'home-gem'
        home_gem.mkdir()
        (home_gem / '.gemini').symlink_to(real_store / '.gemini')
        self.assertEqual(antigravity_trust.session_settings(made, home=home_gem), {})

        home_cli = self.root / 'home-cli'
        (home_cli / '.gemini').mkdir(parents=True)
        (home_cli / '.gemini' / 'antigravity-cli').symlink_to(real_agy)
        self.assertEqual(antigravity_trust.session_settings(made, home=home_cli), {})

        home_file = self.root / 'home-file'
        (home_file / '.gemini' / 'antigravity-cli').mkdir(parents=True)
        (home_file / '.gemini' / 'antigravity-cli' / 'settings.json').symlink_to(target_settings)
        self.assertEqual(antigravity_trust.session_settings(made, home=home_file), {})

        # Hard-linked settings.json
        self.write_settings({'trustedWorkspaces': [str(self.repo)]})
        hardlink = self.root / 'hardlink.json'
        os.link(self.settings, hardlink)
        self.assertEqual(antigravity_trust.session_settings(made), {})
        hardlink.unlink()

        # Non-regular: FIFO and directory
        self.settings.unlink()
        os.mkfifo(self.settings)
        self.assertEqual(antigravity_trust.session_settings(made), {})
        self.settings.unlink()
        self.settings.mkdir()
        self.assertEqual(antigravity_trust.session_settings(made), {})
        self.settings.rmdir()

        # Duplicate key with non-empty second list (ordinary last-key-wins would accept!), non-finite, deep nesting
        deep = '{"deep": ' + ('[' * 2000) + '0' + (']' * 2000) + f', "trustedWorkspaces": ["{self.repo}"]}}'
        for raw in (
            '{not json',
            '["a list"]',
            f'{{"trustedWorkspaces": [], "trustedWorkspaces": ["{self.repo}"]}}',
            f'{{"trustedWorkspaces": ["{self.repo}"], "nested": {{"a": 1, "a": 2}}}}',
            f'{{"trustedWorkspaces": ["{self.repo}"], "x": NaN}}',
            f'{{"trustedWorkspaces": ["{self.repo}"], "x": Infinity}}',
            f'{{"trustedWorkspaces": ["{self.repo}"], "x": -Infinity}}',
            f'{{"trustedWorkspaces": ["{self.repo}"], "x": 1e400}}',
            f'{{"trustedWorkspaces": ["{self.repo}"], "x": -1e400}}',
            f'{{"trustedWorkspaces": ["{self.repo}"],}}',
            deep,
            b'\xff\xfe{"trustedWorkspaces": []}',
        ):
            with self.subTest(raw=raw[:60]):
                self.write_settings(raw)
                self.assertEqual(antigravity_trust.session_settings(made), {})

        # Foreign owner (st_uid != os.geteuid()) refused.
        self.write_settings({'trustedWorkspaces': [str(self.repo)]})
        with mock.patch.object(antigravity_trust.os, 'geteuid', return_value=os.geteuid() + 1):
            self.assertEqual(antigravity_trust.session_settings(made), {})

        # Concurrent modification during settings read (before fstat != after fstat) refused.
        orig_fstat = os.fstat
        settings_ino = self.settings.stat().st_ino
        seen_settings_fstat = [0]

        def mutated_fstat(fd):
            st = orig_fstat(fd)
            if st.st_ino == settings_ino:
                seen_settings_fstat[0] += 1
                if seen_settings_fstat[0] == 2:
                    vals = list(st)
                    # Bump st_mtime_ns / st_mtime via os.stat_result copy with modified mtime
                    vals[8] = vals[8] + 1
                    return os.stat_result(vals)
            return st

        with mock.patch.object(antigravity_trust.os, 'fstat', side_effect=mutated_fstat):
            self.assertEqual(antigravity_trust.session_settings(made), {})
        self.assertEqual(seen_settings_fstat[0], 2)

    def test_vertex_home_is_isolated_and_symlinked_vertex_home_is_refused(self):
        made = self.make_wt('feature/vertex')
        wt = Path(made['path']).resolve()

        # Default home trusted, Vertex home empty -> Vertex launch gets {}.
        self.write_settings({'trustedWorkspaces': [str(self.repo)]}, target=self.settings)
        self.write_settings({'trustedWorkspaces': []}, target=self.vertex_settings)
        self.assertEqual(antigravity_trust.session_settings(made, credential=antigravity_provider.VERTEX), {})
        self.assertEqual(antigravity_trust.session_settings(made, credential=None), {'trustedWorkspaces': [str(wt)]})

        # Vertex home trusted, default home empty -> Vertex launch gets trust, default gets {}.
        self.write_settings({'trustedWorkspaces': []}, target=self.settings)
        self.write_settings({'trustedWorkspaces': [str(self.repo)]}, target=self.vertex_settings)
        self.assertEqual(antigravity_trust.session_settings(made, credential=antigravity_provider.VERTEX),
                         {'trustedWorkspaces': [str(wt)]})
        self.assertEqual(antigravity_trust.session_settings(made, credential=None), {})

        # Symlinked VERTEX_HOME refused without resolving.
        real_vertex = self.root / 'real-vertex'
        self.write_settings({'trustedWorkspaces': [str(self.repo)]},
                            target=real_vertex / '.gemini' / 'antigravity-cli' / 'settings.json')
        link_vertex = self.root / 'linked-vertex'
        link_vertex.symlink_to(real_vertex)
        with mock.patch.object(antigravity_provider, 'VERTEX_HOME', link_vertex):
            self.assertEqual(antigravity_trust.session_settings(made, credential=antigravity_provider.VERTEX), {})


class ProjectStoreTrustTests(AgySessionTrustCase):
    def setUp(self):
        super().setUp()
        # Default to a verified 1.5.30 executable so project-store tests work even in CI without agy;
        # dedicated version-gate, cache-key, binding, and version-detection tests override/stop this.
        fake_bin_dir = self.root / 'verified-bin'
        fake_bin_dir.mkdir()
        self.fake_agy_bin = fake_bin_dir / 'agy'
        self.fake_agy_bin.write_text('#!/bin/sh\necho 1.5.30\n', encoding='utf-8')
        self.fake_agy_bin.chmod(0o700)
        self._ver_patcher = mock.patch.object(
            antigravity_trust, '_verified_agy_executable',
            return_value=(str(self.fake_agy_bin), '1.5.30'),
        )
        self._ver_patcher.start()
        self.addCleanup(self._ver_patcher.stop)

    def _project_payload(self, *, git_uri=None, folder_uri=None):
        resources = []
        if git_uri is not None:
            resources.append({'gitFolder': {'folderUri': git_uri, 'defaultBranch': 'main'}})
        if folder_uri is not None:
            resources.append({'folderUri': folder_uri})
        return {
            'id': '54e9f6d2-5ef5-4034-9c51-8cb7e35e5b85',
            'name': 'demo',
            'projectResources': {'resources': resources},
            'permissionGrants': {'v2Migrated': True},
            'settings': {},
            'isWorkspaceOnly': False,
        }

    def test_project_git_folder_and_folder_uri_trust_without_trusted_workspaces_entry(self):
        made = self.make_wt('feature/proj-trust')
        wt_real = str(Path(made['path']).resolve())
        self.write_project('default-cli-project.json', {
            'id': 'default-cli-project', 'name': 'CLI Project', 'projectResources': {},
        })
        self.write_project('sidecar.json', {
            'id': '7a258dce-e0de-4e2d-ab71-0617671642e4', 'name': 'swarm/board',
            'projectResources': {}, 'sidecar': {'sidecarId': 'swarm/board'},
        })
        # Non-.json files and subdirectories named *.json are ignored (matching agy 1.5.30).
        (self.projects_dir / 'README.txt').write_text('not json\n', encoding='utf-8')
        (self.projects_dir / 'dir.json').mkdir()

        # 1. Missing settings.json + gitFolder.folderUri -> trusted, never writes files.
        proj = self.write_project('54e9f6d2.json', self._project_payload(git_uri=f'file://{self.repo}'))
        before_bytes = proj.read_bytes()
        before_stat = proj.stat()
        self.assertEqual(antigravity_trust.session_settings(made), {'trustedWorkspaces': [wt_real]})
        self.assertFalse(self.settings.exists())
        self.assertEqual(proj.read_bytes(), before_bytes)
        self.assertEqual(proj.stat().st_mtime_ns, before_stat.st_mtime_ns)

        # 2. Empty trustedWorkspaces or null trustedWorkspaces in settings.json still falls through to projects.
        for settings_obj in ({}, {'trustedWorkspaces': []}, {'trustedWorkspaces': None}):
            with self.subTest(settings_obj=settings_obj):
                self.write_settings(settings_obj)
                self.assertEqual(antigravity_trust.session_settings(made), {'trustedWorkspaces': [wt_real]})

        # 3. Direct folderUri, trailing slash, snake_case protojson aliases, null oneof sibling,
        #    mixed resources, and a full Project exercising all verified 1.5.30 schema fields.
        full_valid = {
            'id': '54e9f6d2-5ef5-4034-9c51-8cb7e35e5b85',
            'name': 'demo',
            'projectResources': {'resources': [
                {'google3': {'forkType': 'FORK_TYPE_PIPER'}},
                {'remoteResource': {
                    'type': 'github', 'resourceId': 'r1', 'displayName': 'demo',
                    'iconUrl': 'https://example.invalid/i.png', 'url': 'https://example.invalid/repo',
                    'isPrivate': True, 'defaultBranch': 'main',
                }},
                {'gitFolder': {'folderUri': f'file://{self.repo}', 'defaultBranch': 'main', 'allowWrite': True}},
            ]},
            'environments': {'environments': [
                {'id': 'env-1', 'name': 'dev', 'resources': {'resources': [
                    {'folderUri': 'file:///tmp/other'},
                ]}},
            ]},
            'projectConversations': {'conversations': [
                {'conversationId': 'c1', 'environmentId': 'env-1'},
            ]},
            'permissionGrants': {
                'permissionGrants': {'allow': ['git status'], 'deny': ['rm -rf /'], 'ask': ['git push']},
                'v2Migrated': True,
                'v2GeCleanupDone': False,
            },
            'settings': {
                'fileAccessPolicy': 'AGENT_SETTING_POLICY_ALLOW',
                'internetPolicy': 2,
                'sandboxMode': True,
                'autoExecutionPolicy': 'CASCADE_COMMANDS_AUTO_EXECUTION_AUTO',
                'artifactReviewMode': 'ARTIFACT_REVIEW_MODE_AUTO',
                'enablePermissionedGithub': False,
                'shellSetupScript': 'echo hi',
                'permissionPreset': 'AGENT_PERMISSION_PRESET_DEFAULT',
                'securityPlugins': {
                    'default': {'cli': {'enabled': True}, 'vetted': {'enabled': False}},
                },
            },
            'updatedAt': '2026-12-08T15:49:00.123456789+05:30',
            'isWorkspaceOnly': False,
            'archived': False,
            'backendType': 'BACKEND_TYPE_LOCAL',
            'coordinator': {'goal': 'ship', 'icon': 'box', 'color': 'blue', 'instructions': 'careful'},
            'sidecar': {'sidecarId': 'sc-1'},
        }
        variants = [
            ('direct-folderUri', self._project_payload(folder_uri=f'file://{self.repo}')),
            ('trailing-slash', self._project_payload(git_uri=f'file://{self.repo}/')),
            ('snake-case-git', {'project_resources': {'resources': [{'git_folder': {'folder_uri': f'file://{self.repo}'}}]}}),
            ('snake-case-folder', {'project_resources': {'resources': [{'folder_uri': f'file://{self.repo}'}]}}),
            ('null-sibling-oneof', {'projectResources': {'resources': [{'gitFolder': None, 'folderUri': f'file://{self.repo}'}]}}),
            ('valid-surrogate-pair', (
                '{"name": "\\ud83d\\ude00", "settings": {"securityPlugins": {"\\ud83d\\ude00": {"cli": {"enabled": true}}}}, '
                f'"projectResources": {{"resources": [{{"gitFolder": {{"folderUri": "file://{self.repo}"}}}}]}}}}'
            )),
            ('full-schema', full_valid),
        ]
        for label, payload in variants:
            with self.subTest(variant=label):
                self.write_project('54e9f6d2.json', payload)
                self.assertEqual(antigravity_trust.session_settings(made), {'trustedWorkspaces': [wt_real]})

        # 4. Percent-encoded folder name (spaces) matches canonical path (agy LocalPathToURI writes %20).
        spaced_repo = self.root / 'apps' / 'my repo'
        _git(self.root, 'init', '-b', 'main', str(spaced_repo))
        _git(spaced_repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
             'commit', '--allow-empty', '-m', 'Initial')
        spaced_made = worktrees.create(str(spaced_repo), 'feature/spaced')
        self.addCleanup(spaced_made.close)
        spaced_wt = str(Path(spaced_made['path']).resolve())
        encoded_uri = f'file://{spaced_repo.parent}/my%20repo'
        self.write_project('54e9f6d2.json', self._project_payload(git_uri=encoded_uri))
        self.assertEqual(antigravity_trust.session_settings(spaced_made), {'trustedWorkspaces': [spaced_wt]})

    def test_project_store_refuses_non_exact_paths_environments_and_ambiguous_uris(self):
        made = self.make_wt('feature/proj-non-exact')
        child = self.repo / 'sub'
        child.mkdir()
        sibling = self.root / 'apps' / 'other'
        sibling.mkdir()
        repo_link = self.root / 'apps' / 'demo-link'
        repo_link.symlink_to(self.repo)

        bad_uris = [
            f'file://{self.repo.parent}',
            'file:///',
            f'file://{child}',
            f'file://{sibling}',
            f'file://{repo_link}',
            str(self.repo),
            f'https://example.invalid{self.repo}',
            f'file://localhost{self.repo}',
            f'file://user@{self.repo}',
            f'file://{self.repo}?x=1',
            f'file://{self.repo}#frag',
            f'file://{self.repo}\\',
            f'file://{self.repo}%ZZ',
            f'file://{self.repo}%2',
            f'file://{self.repo.parent}%2F{self.repo.name}',
            f'file://{self.repo.parent}%5C{self.repo.name}',
            f'file://{self.repo}%00',
            f'file://{self.repo}//',
            f'file://{self.repo.parent}//{self.repo.name}',
            f'file://{self.repo.parent}/./{self.repo.name}',
            f'file://{self.repo.parent}/../apps/{self.repo.name}',
            f'file://{self.repo}\x01',
        ]
        for uri in bad_uris:
            with self.subTest(uri=uri):
                self.write_project('p.json', self._project_payload(git_uri=uri))
                self.assertEqual(antigravity_trust.session_settings(made), {})

        # environments[].resources, google3, and remoteResource alone do NOT grant trust in agy 1.5.30.
        non_granting = [
            {'environments': {'environments': [{'resources': {'resources': [
                {'gitFolder': {'folderUri': f'file://{self.repo}'}},
            ]}}]}},
            {'projectResources': {'resources': [{'google3': {'forkType': 'FORK_TYPE_PIPER'}}]}},
            {'projectResources': {'resources': [{'remoteResource': {'url': f'file://{self.repo}'}}]}},
            {'projectResources': None},
            {'projectResources': {'resources': None}},
            {'projectResources': {'resources': [{}]}},
            {'projectResources': {'resources': [{'gitFolder': {}}]}},
            {'projectResources': {'resources': [{'folderUri': ''}]}},
        ]
        for payload in non_granting:
            with self.subTest(non_granting=payload):
                self.write_project('p.json', payload)
                self.assertEqual(antigravity_trust.session_settings(made), {})

    def test_project_store_guards_full_schema_version_symlinks_caps_and_logs_agy_version(self):
        made = self.make_wt('feature/proj-guards')
        valid_payload = self._project_payload(git_uri=f'file://{self.repo}')

        # 1. Symlinks on config, projects, and project .json file are refused under verified 1.5.30
        #    with the specific O_NOFOLLOW refusal (r2 Finding 5).
        real_store = self.root / 'proj-redirect'
        real_projects = real_store / '.gemini' / 'config' / 'projects'
        real_projects.mkdir(parents=True)
        real_file = real_projects / 'p.json'
        real_file.write_text(json.dumps(valid_payload), encoding='utf-8')

        home_cfg = self.root / 'home-cfg-link'
        (home_cfg / '.gemini').mkdir(parents=True)
        (home_cfg / '.gemini' / 'config').symlink_to(real_store / '.gemini' / 'config')

        home_projs = self.root / 'home-projs-link'
        (home_projs / '.gemini' / 'config').mkdir(parents=True)
        (home_projs / '.gemini' / 'config' / 'projects').symlink_to(real_projects)

        home_pfile = self.root / 'home-pfile-link'
        (home_pfile / '.gemini' / 'config' / 'projects').mkdir(parents=True)
        (home_pfile / '.gemini' / 'config' / 'projects' / 'p.json').symlink_to(real_file)

        for label, bad_home, expected_msg in (
            ('config-link', home_cfg, "Unsafe directory component 'config'"),
            ('projects-link', home_projs, "Unsafe directory component 'projects'"),
            ('file-link', home_pfile, "Cannot safely open 'p.json'"),
        ):
            with self.subTest(symlink=label), self.assertLogs(antigravity_trust.LOG, level='WARNING') as logs:
                self.assertEqual(antigravity_trust.session_settings(made, home=bad_home), {})
            self.assertTrue(
                any(expected_msg in m and 'agy 1.5.30, verified 1.5.30' in m for m in logs.output),
                logs.output,
            )

        # 2. Hard link, FIFO, foreign owner, oversized file, aggregate size cap, too many json files,
        #    bounded directory enumeration cap, and concurrent fstat change.
        pfile = self.write_project('p.json', valid_payload)
        hardlink = self.root / 'proj-hardlink.json'
        os.link(pfile, hardlink)
        with self.assertLogs(antigravity_trust.LOG, level='WARNING'):
            self.assertEqual(antigravity_trust.session_settings(made), {})
        hardlink.unlink()

        pfile.unlink()
        os.mkfifo(pfile)
        with self.assertLogs(antigravity_trust.LOG, level='WARNING'):
            self.assertEqual(antigravity_trust.session_settings(made), {})
        pfile.unlink()

        pfile = self.write_project('p.json', valid_payload)
        with mock.patch.object(antigravity_trust.os, 'geteuid', return_value=os.geteuid() + 1), \
                self.assertLogs(antigravity_trust.LOG, level='WARNING'):
            self.assertEqual(antigravity_trust.session_settings(made), {})

        with mock.patch.object(antigravity_trust, 'MAX_PROJECT_JSON_BYTES', 10), \
                self.assertLogs(antigravity_trust.LOG, level='WARNING'):
            self.assertEqual(antigravity_trust.session_settings(made), {})

        with mock.patch.object(antigravity_trust, 'MAX_PROJECTS_TOTAL_BYTES', 10), \
                self.assertLogs(antigravity_trust.LOG, level='WARNING'):
            self.assertEqual(antigravity_trust.session_settings(made), {})

        with mock.patch.object(antigravity_trust, 'MAX_PROJECT_FILES', 0), \
                self.assertLogs(antigravity_trust.LOG, level='WARNING'):
            self.assertEqual(antigravity_trust.session_settings(made), {})

        # Non-.json files count toward MAX_PROJECT_DIR_ENTRIES so streaming scandir stops early.
        extra_txt = []
        for idx in range(5):
            txt = self.projects_dir / f'noise-{idx}.txt'
            txt.write_text('x', encoding='utf-8')
            extra_txt.append(txt)
        try:
            with mock.patch.object(antigravity_trust, 'MAX_PROJECT_DIR_ENTRIES', 3), \
                    self.assertLogs(antigravity_trust.LOG, level='WARNING'):
                self.assertEqual(antigravity_trust.session_settings(made), {})
        finally:
            for txt in extra_txt:
                txt.unlink()

        orig_fstat = os.fstat
        pfile_ino = pfile.stat().st_ino
        seen_pfile_fstat = [0]

        def mutated_proj_fstat(fd):
            st = orig_fstat(fd)
            if st.st_ino == pfile_ino:
                seen_pfile_fstat[0] += 1
                if seen_pfile_fstat[0] == 2:
                    vals = list(st)
                    vals[8] = vals[8] + 1
                    return os.stat_result(vals)
            return st

        with mock.patch.object(antigravity_trust.os, 'fstat', side_effect=mutated_proj_fstat), \
                self.assertLogs(antigravity_trust.LOG, level='WARNING'):
            self.assertEqual(antigravity_trust.session_settings(made), {})
        self.assertEqual(seen_pfile_fstat[0], 2)

        # 3. Complete Project schema validation (r1 Finding 1): malformed JSON, duplicate keys, non-finite,
        #    deep nesting, unknown/unverified fields, invalid scalar/message/enum/timestamp/repeated/map types,
        #    conflicting protojson aliases, and conflicting oneof branches.
        bad_projects = [
            '{bad json',
            '[]',
            b'\xff\xfe{}',
            b'\xef\xbb\xbf' + json.dumps(valid_payload).encode('utf-8'),
            f'{{"projectResources": {{}}, "projectResources": {{"resources": [{{"folderUri": "file://{self.repo}"}}]}}}}',
            f'{{"projectResources": {{"resources": [{{"folderUri": "file://{self.repo}"}}]}}, "backendType": NaN}}',
            f'{{"projectResources": {{"resources": [{{"folderUri": "file://{self.repo}"}}]}}, "backendType": 1e400}}',
            # r2 Finding 1: unpaired Unicode surrogates in strings and map keys are refused
            f'{{"name": "\\ud800", "projectResources": {{"resources": [{{"gitFolder": {{"folderUri": "file://{self.repo}"}}}}]}}}}',
            f'{{"id": "\\udc00", "projectResources": {{"resources": [{{"gitFolder": {{"folderUri": "file://{self.repo}"}}}}]}}}}',
            f'{{"name": "\\udc00\\ud800", "projectResources": {{"resources": [{{"gitFolder": {{"folderUri": "file://{self.repo}"}}}}]}}}}',
            f'{{"name": "\\ud800a", "projectResources": {{"resources": [{{"gitFolder": {{"folderUri": "file://{self.repo}"}}}}]}}}}',
            f'{{"settings": {{"securityPlugins": {{"\\ud800": {{"cli": {{"enabled": true}}}}}}}}, "projectResources": {{"resources": [{{"gitFolder": {{"folderUri": "file://{self.repo}"}}}}]}}}}',
            # r1 Finding 1 specific regressions: id:123, settings:[], defaultBranch:42, conflicting isWorkspaceOnly aliases
            json.dumps({**valid_payload, 'id': 123}),
            json.dumps({**valid_payload, 'name': True}),
            json.dumps({**valid_payload, 'settings': []}),
            json.dumps({**valid_payload, 'projectResources': {'resources': [
                {'gitFolder': {'folderUri': f'file://{self.repo}', 'defaultBranch': 42}},
            ]}}),
            json.dumps({**valid_payload, 'projectResources': {'resources': [
                {'gitFolder': {'folderUri': f'file://{self.repo}', 'allowWrite': 'true'}},
            ]}}),
            json.dumps({**valid_payload, 'isWorkspaceOnly': False, 'is_workspace_only': False}),
            json.dumps({**valid_payload, 'isWorkspaceOnly': False, 'is_workspace_only': None}),
            # Unknown / unverified fields at top level and nested messages
            json.dumps({**valid_payload, 'version': 2}),
            json.dumps({**valid_payload, 'schemaVersion': '2'}),
            json.dumps({**valid_payload, 'unknownFutureField': 'x'}),
            json.dumps({**valid_payload, 'settings': {'unknownSetting': True}}),
            json.dumps({**valid_payload, 'projectResources': {'resources': [
                {'gitFolder': {'folderUri': f'file://{self.repo}', 'unknownNested': 'x'}},
            ]}}),
            # Other conflicting protojson aliases
            json.dumps({**valid_payload, 'permissionGrants': {}, 'permission_grants': None}),
            json.dumps({**valid_payload, 'updatedAt': '2026-12-08T15:49:00Z', 'updated_at': None}),
            json.dumps({**valid_payload, 'backendType': 'BACKEND_TYPE_LOCAL', 'backend_type': None}),
            json.dumps({**valid_payload, 'sidecar': {'sidecarId': 'a', 'sidecar_id': 'a'}}),
            json.dumps({'projectResources': {'resources': [{'folderUri': f'file://{self.repo}'}]}, 'project_resources': None}),
            # Invalid enums
            json.dumps({**valid_payload, 'backendType': 'BOGUS_BACKEND'}),
            json.dumps({**valid_payload, 'backendType': 99}),
            json.dumps({**valid_payload, 'backendType': 1.5}),
            json.dumps({**valid_payload, 'backendType': '1'}),
            json.dumps({**valid_payload, 'settings': {'fileAccessPolicy': 'NOPE'}}),
            json.dumps({**valid_payload, 'projectResources': {'resources': [
                {'google3': {'forkType': 'NOPE'}},
            ]}}),
            # Invalid RFC 3339 google.protobuf.Timestamp values
            json.dumps({**valid_payload, 'updatedAt': 12345}),
            json.dumps({**valid_payload, 'updatedAt': 'not-a-timestamp'}),
            json.dumps({**valid_payload, 'updatedAt': '2026-02-29T00:00:00Z'}),
            json.dumps({**valid_payload, 'updatedAt': '2026-12-08t15:49:00Z'}),
            json.dumps({**valid_payload, 'updatedAt': '2026-12-08T15:49:00.1234567890Z'}),
            json.dumps({**valid_payload, 'updatedAt': '0001-01-01T00:00:00+01:00'}),
            json.dumps({**valid_payload, 'updatedAt': '2026-12-08T15:49:00+24:00'}),
            # Invalid repeated/map/nested fields
            json.dumps({**valid_payload, 'permissionGrants': {'permissionGrants': {'allow': [123]}}}),
            json.dumps({**valid_payload, 'permissionGrants': {'permissionGrants': {'allow': [None]}}}),
            json.dumps({**valid_payload, 'settings': {'securityPlugins': {'default': None}}}),
            json.dumps({**valid_payload, 'settings': {'securityPlugins': {'default': {'cli': {'enabled': 'yes'}}}}}),
            json.dumps({**valid_payload, 'environments': []}),
            json.dumps({**valid_payload, 'environments': {'environments': [{'id': 123}]}}),
            json.dumps({**valid_payload, 'coordinator': {'goal': 1}}),
            # Malformed projectResources / Resource types and oneof conflicts
            json.dumps({'projectResources': []}),
            json.dumps({'projectResources': {'resources': {}}}),
            json.dumps({'projectResources': {'resources': [None]}}),
            json.dumps({'projectResources': {'resources': [f'file://{self.repo}']}}),
            json.dumps({'projectResources': {'resources': [{'folderUri': 123}]}}),
            json.dumps({'projectResources': {'resources': [{'gitFolder': f'file://{self.repo}'}]}}),
            json.dumps({'projectResources': {'resources': [{'gitFolder': {'folderUri': 123}}]}}),
            json.dumps({'projectResources': {'resources': [{'google3': 'bad'}]}}),
            json.dumps({'projectResources': {'resources': [{'remoteResource': []}]}}),
            json.dumps({'projectResources': {'resources': [
                {'folderUri': f'file://{self.repo}', 'folder_uri': None},
            ]}}),
            json.dumps({'projectResources': {'resources': [
                {'gitFolder': {'folderUri': f'file://{self.repo}', 'folder_uri': None}},
            ]}}),
            json.dumps({'projectResources': {'resources': [
                {'folderUri': f'file://{self.repo}', 'gitFolder': {'folderUri': f'file://{self.repo}'}},
            ]}}),
            json.dumps({'projectResources': {'resources': [
                {'folderUri': f'file://{self.repo}', 'gitFolder': {}},
            ]}}),
            json.dumps({'projectResources': {'resources': [
                {'folderUri': '', 'gitFolder': {'folderUri': f'file://{self.repo}'}},
            ]}}),
            json.dumps({'projectResources': {'resources': [
                {'gitFolder': {'folderUri': f'file://{self.repo}'}, 'google3': {}},
            ]}}),
        ]
        # Keep a valid matching project alongside each bad project to prove one bad file fails closed
        # regardless of sort order (before AND after 'a-good.json').
        self.write_project('a-good.json', valid_payload)
        for bad in bad_projects:
            with self.subTest(bad=bad[:90]), self.assertLogs(antigravity_trust.LOG, level='WARNING'):
                self.write_project('z-bad.json', bad)
                self.assertEqual(antigravity_trust.session_settings(made), {})
        (self.projects_dir / 'z-bad.json').unlink()
        (self.projects_dir / 'p.json').unlink()
        self.assertEqual(antigravity_trust.session_settings(made), {'trustedWorkspaces': [str(Path(made['path']).resolve())]})

        # 4. Invalid/non-string settings.json trustedWorkspaces refuses trust even when a valid project matches!
        for bad_settings in (
            {'trustedWorkspaces': str(self.repo)},
            {'trustedWorkspaces': [123, str(self.repo)]},
            '{corrupt',
        ):
            with self.subTest(bad_settings=bad_settings), self.assertLogs(antigravity_trust.LOG, level='WARNING'):
                self.write_settings(bad_settings)
                self.assertEqual(antigravity_trust.session_settings(made), {})

    def test_project_trust_gated_on_verified_agy_version_while_settings_trust_remains(self):
        """r1 Finding 2: project-derived trust requires an exact verified agy version (1.5.30);
        unknown or other versions are refused with a warning naming the version, while exact
        settings.json trustedWorkspaces entries still work."""
        made = self.make_wt('feature/proj-version-gate')
        wt_real = str(Path(made['path']).resolve())
        self.write_project('p.json', self._project_payload(git_uri=f'file://{self.repo}'))

        for bad_ver in ('1.9.99', '1.5.31', 'unknown', ''):
            with self.subTest(agy_version=bad_ver), \
                    mock.patch.object(antigravity_trust, '_verified_agy_executable', return_value=(str(self.fake_agy_bin), bad_ver)), \
                    self.assertLogs(antigravity_trust.LOG, level='WARNING') as logs:
                self.assertEqual(antigravity_trust.session_settings(made), {})
            self.assertTrue(any('verified 1.5.30' in m and f'agy {bad_ver}' in m for m in logs.output), logs.output)

        # Missing verified executable refuses project-derived trust even if version string were somehow 1.5.30.
        with mock.patch.object(antigravity_trust, '_verified_agy_executable', return_value=(None, '1.5.30')), \
                self.assertLogs(antigravity_trust.LOG, level='WARNING'):
            self.assertEqual(antigravity_trust.session_settings(made), {})

        # Exact settings.json trustedWorkspaces still grants trust even on unverified/unknown agy versions,
        # and does not pin a binary.
        self.write_settings({'trustedWorkspaces': [str(self.repo)]})
        for ver in ('1.9.99', 'unknown'):
            with self.subTest(settings_with_version=ver), \
                    mock.patch.object(antigravity_trust, '_verified_agy_executable', return_value=(str(self.fake_agy_bin), ver)):
                res = antigravity_trust.session_settings(made)
                self.assertEqual(res, {'trustedWorkspaces': [wt_real]})
                self.assertIsNone(antigravity_trust.session_binary(res))

    def test_post_scan_revalidation_refuses_revoked_edited_or_swapped_project_and_dir(self):
        """r1 Finding 3: if a matching project file is removed/edited OR projects/ is replaced
        while subsequent project files are scanned, post-scan re-validation refuses trust."""
        made = self.make_wt('feature/proj-reval')
        valid_match = self._project_payload(git_uri=f'file://{self.repo}')
        other_proj = {'id': 'other', 'name': 'other', 'projectResources': {}}

        def run_with_mutation(mutate_on_second):
            a_file = self.write_project('a-match.json', valid_match)
            b_file = self.write_project('b-other.json', other_proj)
            orig_read = antigravity_trust._read_regular_file_bytes
            triggered = [False]

            def hooked_read(dir_fd, name, **kw):
                res = orig_read(dir_fd, name, **kw)
                if name == 'b-other.json' and not triggered[0]:
                    triggered[0] = True
                    mutate_on_second(a_file, b_file)
                return res

            with mock.patch.object(antigravity_trust, '_read_regular_file_bytes', side_effect=hooked_read), \
                    self.assertLogs(antigravity_trust.LOG, level='WARNING'):
                result = antigravity_trust.session_settings(made)
            self.assertTrue(triggered[0])
            self.assertEqual(result, {})

        # 1. Matching project file deleted while scanning b-other.json.
        run_with_mutation(lambda a, _b: a.unlink())
        (self.projects_dir / 'b-other.json').unlink()

        # 2. Matching project file edited (revoked) while scanning b-other.json.
        run_with_mutation(lambda a, _b: a.write_text(json.dumps(other_proj), encoding='utf-8'))
        (self.projects_dir / 'a-match.json').unlink()
        (self.projects_dir / 'b-other.json').unlink()

        # 3. Matching project file replaced by symlink while scanning b-other.json.
        target = self.root / 'sym-proj-target.json'
        target.write_text(json.dumps(valid_match), encoding='utf-8')
        run_with_mutation(lambda a, _b: (a.unlink(), a.symlink_to(target)))
        (self.projects_dir / 'a-match.json').unlink()
        (self.projects_dir / 'b-other.json').unlink()

        # 4. projects/ directory itself swapped while scanning b-other.json.
        moved_dir = self.root / 'moved-projects-dir'

        def swap_projects_dir(_a, _b):
            self.projects_dir.rename(moved_dir)
            self.projects_dir.mkdir()
            (self.projects_dir / 'a-match.json').write_text(json.dumps(valid_match), encoding='utf-8')
            (self.projects_dir / 'b-other.json').write_text(json.dumps(other_proj), encoding='utf-8')

        run_with_mutation(swap_projects_dir)
        shutil.rmtree(moved_dir)

        # 5. r2 Finding 4: projects/ directory renamed away or replaced immediately before the
        #    matching-file reread (after reopened_fd is already open) must be caught by the
        #    post-reread pathname identity re-check.
        for label, replace_with_new in (('renamed-away', False), ('replaced-with-new', True)):
            with self.subTest(post_reread_dir=label):
                self.write_project('a-match.json', valid_match)
                orig_read = antigravity_trust._read_regular_file_bytes
                read_calls = [0]
                moved_reread = self.root / f'moved-reread-{label}'

                def mutate_before_reread(dir_fd, name, **kw):
                    if name == 'a-match.json':
                        read_calls[0] += 1
                        if read_calls[0] == 2:
                            self.projects_dir.rename(moved_reread)
                            if replace_with_new:
                                self.projects_dir.mkdir()
                                (self.projects_dir / 'a-match.json').write_text(
                                    json.dumps(valid_match), encoding='utf-8',
                                )
                    return orig_read(dir_fd, name, **kw)

                with mock.patch.object(antigravity_trust, '_read_regular_file_bytes', side_effect=mutate_before_reread), \
                        self.assertLogs(antigravity_trust.LOG, level='WARNING'):
                    self.assertEqual(antigravity_trust.session_settings(made), {})
                self.assertEqual(read_calls[0], 2)
                shutil.rmtree(moved_reread, ignore_errors=True)
                shutil.rmtree(self.projects_dir, ignore_errors=True)

    def test_version_cache_key_detects_replaced_executable_with_same_size_and_mtime(self):
        """r2 Finding 3: replacing the executable at the same path with identical size and mtime_ns
        must bust the version cache via st_ino / st_ctime_ns and refuse the unverified replacement."""
        self._ver_patcher.stop()
        saved_cache = antigravity_trust._version_cache
        self.addCleanup(setattr, antigravity_trust, '_version_cache', saved_cache)
        antigravity_trust._version_cache = (None, 'unknown')

        made = self.make_wt('feature/cache-key')
        wt_real = str(Path(made['path']).resolve())
        self.write_project('p.json', self._project_payload(git_uri=f'file://{self.repo}'))

        swap_dir = self.root / 'swap-bin'
        swap_dir.mkdir()
        bin_path = swap_dir / 'agy'
        body_1530 = '#!/bin/sh\necho 1.5.30\n'
        body_1999 = '#!/bin/sh\necho 1.9.99\n'
        self.assertEqual(len(body_1530), len(body_1999))
        bin_path.write_text(body_1530, encoding='utf-8')
        bin_path.chmod(0o700)
        orig_stat = bin_path.stat()

        with mock.patch.object(antigravity_provider, 'agy_binary', return_value=str(bin_path)):
            res1 = antigravity_trust.session_settings(made)
            self.assertEqual(res1, {'trustedWorkspaces': [wt_real]})
            self.assertEqual(antigravity_trust.session_binary(res1), str(bin_path.resolve()))

            # Replace atomically with a new inode carrying identical size and mtime_ns.
            replacement = swap_dir / 'agy.new'
            replacement.write_text(body_1999, encoding='utf-8')
            replacement.chmod(0o700)
            os.utime(replacement, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
            os.replace(replacement, bin_path)
            new_stat = bin_path.stat()
            self.assertEqual(new_stat.st_size, orig_stat.st_size)
            self.assertEqual(new_stat.st_mtime_ns, orig_stat.st_mtime_ns)
            self.assertNotEqual(new_stat.st_ino, orig_stat.st_ino)

            with self.assertLogs(antigravity_trust.LOG, level='WARNING') as logs:
                self.assertEqual(antigravity_trust.session_settings(made), {})
            self.assertTrue(any('1.9.99' in m for m in logs.output), logs.output)

    def test_project_trust_binds_exact_verified_executable_across_google_vertex_and_gemini(self):
        """r2 Finding 2: when trust comes from a project file, Google, Vertex, and Gemini launches
        execute the exact verified absolute agy path (ignoring a poisoned PATH with another agy),
        while exact settings.json trust keeps the existing launch command without pinning."""
        self._ver_patcher.stop()
        saved_cache = antigravity_trust._version_cache
        self.addCleanup(setattr, antigravity_trust, '_version_cache', saved_cache)
        antigravity_trust._version_cache = (None, 'unknown')

        dir_1530 = self.root / 'bin-1530'
        dir_1999 = self.root / 'bin-1999'
        dir_1530.mkdir()
        dir_1999.mkdir()
        script_tpl = (
            '#!/usr/bin/env python3\n'
            'import json, os, sys\n'
            'if sys.argv[1:] == ["--version"]:\n'
            '    print("{ver}")\n'
            '    sys.exit(0)\n'
            'print(json.dumps({{"exe": os.path.realpath(__file__), "ver": "{ver}", "argv": sys.argv[1:]}}), flush=True)\n'
        )
        agy_1530 = dir_1530 / 'agy'
        agy_1999 = dir_1999 / 'agy'
        agy_1530.write_text(script_tpl.format(ver='1.5.30'), encoding='utf-8')
        agy_1999.write_text(script_tpl.format(ver='1.9.99'), encoding='utf-8')
        agy_1530.chmod(0o700)
        agy_1999.chmod(0o700)

        made = self.make_wt('feature/bind-exe')
        wt_real = str(Path(made['path']).resolve())
        self.write_project('p.json', self._project_payload(git_uri=f'file://{self.repo}'), directory=self.projects_dir)
        self.write_project('p.json', self._project_payload(git_uri=f'file://{self.repo}'), directory=self.vertex_projects_dir)

        key_file = self.root / 'gemini-bind-key'
        key_file.write_text(FAKE_KEY, encoding='utf-8')
        key_file.chmod(0o600)
        source = Path(terminal_input.__file__).parent
        launch_dir = self.root / 'launch-bind'
        launch_dir.mkdir()
        gemini_script = shutil.copy(source / 'agy_gemini.sh', launch_dir)
        (launch_dir / 'gemini_proxy.py').symlink_to(source / 'gemini_proxy.py')
        poisoned_path = f'{dir_1999}:/usr/bin:/bin'

        with mock.patch.object(antigravity_provider, 'agy_binary', return_value=str(agy_1530)), \
                mock.patch.object(antigravity_provider, 'KEY_FILE', key_file), \
                mock.patch('spend_guard.gemini_ledger', return_value=str(self.root / 'ledger-bind')), \
                mock.patch.object(terminal_input, '__file__', str(launch_dir / 'terminal_input.py')):
            # 1. Google credential: executes exact absolute agy_1530 even when pane PATH selects agy_1999!
            cmd_google = terminal_input.antigravity_command(None, mode='auto', worktree_handle=made)
            self.assertIn(shlex.quote(str(agy_1530)), cmd_google)
            proc_g = subprocess.run(
                ['sh', '-c', cmd_google],
                env=dict(os.environ, PATH=poisoned_path),
                cwd=self.root, capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(proc_g.returncode, 0, proc_g.stderr)
            out_g = json.loads(proc_g.stdout.strip())
            self.assertEqual(out_g['exe'], str(agy_1530.resolve()))
            self.assertEqual(out_g['ver'], '1.5.30')
            self.assertEqual(json.loads(out_g['argv'][out_g['argv'].index('--settings') + 1])['trustedWorkspaces'], [wt_real])

            # 2. Vertex credential: passes --tether-agy-binary <agy_1530> and agy_vertex.main execves it
            #    even when agy_vertex's own provider.agy_binary() resolves to agy_1999!
            cmd_vertex = terminal_input.antigravity_command(antigravity_provider.VERTEX, mode='auto', worktree_handle=made)
            v_tokens = shlex.split(cmd_vertex)
            self.assertIn('--tether-agy-binary', v_tokens)
            self.assertEqual(v_tokens[v_tokens.index('--tether-agy-binary') + 1], str(agy_1530.resolve()))
            v_args = v_tokens[v_tokens.index(str(antigravity_provider.VERTEX_LAUNCHER)) + 1:]

            config = self.root / 'friday-bind.env'
            gcp_key = self.root / 'gcp-bind.json'
            gcp_key.write_text('{}', encoding='utf-8')
            config.write_text(f'GOOGLE_APPLICATION_CREDENTIALS={gcp_key}\nTETHER_FRIDAY_GCP_PROJECT=proj\n', encoding='utf-8')
            with mock.patch.multiple(antigravity_provider, VERTEX_HOME=self.vertex_home, FRIDAY_ENV=config), \
                    mock.patch.object(antigravity_provider, 'agy_binary', return_value=str(agy_1999)), \
                    mock.patch.object(os, 'execve') as execve:
                agy_vertex.main(v_args)
            self.assertEqual(execve.call_args.args[0], str(agy_1530.resolve()))
            self.assertNotIn('--tether-agy-binary', execve.call_args.args[1])

            # Vertex wrapper rejects relative/symlink/missing --tether-agy-binary.
            bad_link = self.root / 'bad-agy-link'
            bad_link.symlink_to(agy_1530)
            for bad_v in (['--tether-agy-binary'], ['--tether-agy-binary', 'agy'], ['--tether-agy-binary', str(bad_link)]):
                with mock.patch.multiple(antigravity_provider, VERTEX_HOME=self.vertex_home, FRIDAY_ENV=config), \
                        mock.patch.object(os, 'execve') as execve:
                    self.assertEqual(agy_vertex.main(bad_v), 1)
                    execve.assert_not_called()

            # 3. Gemini credential: executes exact agy_1530 on BOTH fast path and --settings merge path
            #    even when pane PATH selects agy_1999!
            cmd_gemini = terminal_input.antigravity_command(antigravity_provider.GEMINI_KEY, mode='auto', worktree_handle=made)
            self.assertIn('--tether-agy-binary', cmd_gemini)
            for label, shell_cmd in (
                ('gemini-fast', cmd_gemini),
                ('gemini-merge', f'{cmd_gemini} --settings \'{{"agentMode":"plan"}}\''),
            ):
                with self.subTest(gemini_path=label):
                    proc_gem = subprocess.run(
                        ['sh', '-c', shell_cmd],
                        env=dict(os.environ, PATH=poisoned_path, TETHER_AGY_BINARY=str(agy_1999)),
                        cwd=self.root, capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(proc_gem.returncode, 0, proc_gem.stderr)
                    out_gem = json.loads(proc_gem.stdout.strip())
                    self.assertEqual(out_gem['exe'], str(agy_1530.resolve()))
                    self.assertEqual(out_gem['ver'], '1.5.30')
                    settings_obj = json.loads(out_gem['argv'][out_gem['argv'].index('--settings') + 1])
                    self.assertEqual(settings_obj['trustedWorkspaces'], [wt_real])
                    self.assertEqual(settings_obj['modelProvider'], 'gemini')

            # Gemini wrapper rejects relative/symlink/missing --tether-agy-binary.
            for bad_g in (['--tether-agy-binary'], ['--tether-agy-binary', 'agy'], ['--tether-agy-binary', str(bad_link)]):
                proc_bad = subprocess.run(
                    ['sh', str(gemini_script), str(key_file), *bad_g],
                    env=dict(os.environ, PATH=poisoned_path),
                    cwd=self.root, capture_output=True, text=True, timeout=5,
                )
                self.assertNotEqual(proc_bad.returncode, 0)
                self.assertEqual(proc_bad.stdout, '')

            # 4. Exact settings.json trust keeps bare launcher (no pinned binary).
            self.write_settings({'trustedWorkspaces': [str(self.repo)]}, target=self.settings)
            self.write_settings({'trustedWorkspaces': [str(self.repo)]}, target=self.vertex_settings)
            cmd_g_set = terminal_input.antigravity_command(None, mode='auto', worktree_handle=made)
            cmd_v_set = terminal_input.antigravity_command(antigravity_provider.VERTEX, mode='auto', worktree_handle=made)
            cmd_k_set = terminal_input.antigravity_command(antigravity_provider.GEMINI_KEY, mode='auto', worktree_handle=made)
            self.assertNotIn(str(agy_1530), cmd_g_set)
            self.assertNotIn('--tether-agy-binary', cmd_v_set)
            self.assertNotIn('--tether-agy-binary', cmd_k_set)

    def test_project_trust_refuses_unrecognized_resolved_executable_basename(self):
        """r3 Finding 1: resolving an `agy` symlink to a versioned target like `/opt/agy-1.5.30`
        must refuse project-derived trust (keeping the ordinary launch unchanged across Google,
        Vertex, and Gemini), while recognized names from agents.ANTIGRAVITY_PROCESS_NAMES and
        exact settings.json trust remain allowed."""
        import agents

        self._ver_patcher.stop()
        saved_cache = antigravity_trust._version_cache
        self.addCleanup(setattr, antigravity_trust, '_version_cache', saved_cache)
        antigravity_trust._version_cache = (None, 'unknown')

        opt_dir = self.root / 'opt'
        bin_dir = self.root / 'usr-bin'
        opt_dir.mkdir()
        bin_dir.mkdir()
        versioned_target = opt_dir / 'agy-1.5.30'
        versioned_target.write_text('#!/bin/sh\necho 1.5.30\n', encoding='utf-8')
        versioned_target.chmod(0o700)
        symlink_agy = bin_dir / 'agy'
        symlink_agy.symlink_to(versioned_target)
        self.assertNotIn(versioned_target.name, agents.ANTIGRAVITY_PROCESS_NAMES)

        made = self.make_wt('feature/versioned-target')
        wt_real = str(Path(made['path']).resolve())
        self.write_project('p.json', self._project_payload(git_uri=f'file://{self.repo}'), directory=self.projects_dir)
        self.write_project('p.json', self._project_payload(git_uri=f'file://{self.repo}'), directory=self.vertex_projects_dir)

        key_file = self.root / 'gemini-ver-key'
        key_file.write_text(FAKE_KEY, encoding='utf-8')
        key_file.chmod(0o600)

        # session_binary also refuses an unrecognized basename directly.
        self.assertIsNone(antigravity_trust.session_binary(
            antigravity_trust._SessionTrust({'trustedWorkspaces': [wt_real]}, agy_binary=str(versioned_target))
        ))

        with mock.patch.object(antigravity_provider, 'agy_binary', return_value=str(symlink_agy)), \
                mock.patch.object(antigravity_provider, 'KEY_FILE', key_file), \
                mock.patch('spend_guard.gemini_ledger', return_value=str(self.root / 'ledger-ver')):
            with self.assertLogs(antigravity_trust.LOG, level='WARNING') as logs:
                self.assertEqual(antigravity_trust.session_settings(made), {})
            self.assertTrue(any('agy-1.5.30' in m and 'agy 1.5.30' in m for m in logs.output), logs.output)

            # All three launch routes preserve the ordinary launch command unchanged.
            for cred in (None, antigravity_provider.VERTEX, antigravity_provider.GEMINI_KEY):
                with self.subTest(credential=cred):
                    ordinary = terminal_input.antigravity_command(cred, mode='auto')
                    with self.assertLogs(antigravity_trust.LOG, level='WARNING'):
                        with_wt = terminal_input.antigravity_command(cred, mode='auto', worktree_handle=made)
                    self.assertEqual(with_wt, ordinary)
                    self.assertNotIn(str(versioned_target), with_wt)
                    self.assertNotIn('--tether-agy-binary', with_wt)

            # Exact settings.json trust still works without pinning the unrecognized target.
            self.write_settings({'trustedWorkspaces': [str(self.repo)]}, target=self.settings)
            res_settings = antigravity_trust.session_settings(made)
            self.assertEqual(res_settings, {'trustedWorkspaces': [wt_real]})
            self.assertIsNone(antigravity_trust.session_binary(res_settings))
            self.settings.unlink()

        # Contrast: a symlink resolving to a recognized basename in agents.ANTIGRAVITY_PROCESS_NAMES succeeds.
        recognized_dir = opt_dir / 'v1.5.30'
        recognized_dir.mkdir()
        recognized_target = recognized_dir / agents.ANTIGRAVITY_PROCESS_NAMES[0]
        recognized_target.write_text('#!/bin/sh\necho 1.5.30\n', encoding='utf-8')
        recognized_target.chmod(0o700)
        symlink_agy.unlink()
        symlink_agy.symlink_to(recognized_target)
        antigravity_trust._version_cache = (None, 'unknown')
        with mock.patch.object(antigravity_provider, 'agy_binary', return_value=str(symlink_agy)):
            res_ok = antigravity_trust.session_settings(made)
            self.assertEqual(res_ok, {'trustedWorkspaces': [wt_real]})
            self.assertEqual(antigravity_trust.session_binary(res_ok), str(recognized_target.resolve()))

    def test_version_detection_and_refusal_logging_never_raise(self):
        """r1 Finding 4: non-UTF-8 bytes from agy --version (stdout or stderr) and exceptions in
        version lookup or logging must never propagate out of _agy_version() or session_settings()."""
        self._ver_patcher.stop()
        made = self.make_wt('feature/non-throwing-ver')
        self.write_settings('{corrupt json')

        # Reset version cache around direct _agy_version() calls.
        saved_cache = antigravity_trust._version_cache
        self.addCleanup(setattr, antigravity_trust, '_version_cache', saved_cache)

        # 1. Real subprocess writing invalid UTF-8 on stderr + valid stdout -> decodes cleanly.
        fake_stderr_bin = self.root / 'fake-agy-bad-stderr'
        fake_stderr_bin.write_text(
            '#!/usr/bin/env python3\n'
            'import sys\n'
            'sys.stderr.buffer.write(b"\\xff\\xfe bad stderr\\n")\n'
            'sys.stdout.buffer.write(b"1.5.30\\n")\n',
            encoding='utf-8',
        )
        fake_stderr_bin.chmod(0o700)
        antigravity_trust._version_cache = (None, 'unknown')
        with mock.patch.object(antigravity_provider, 'agy_binary', return_value=str(fake_stderr_bin)), \
                self.assertLogs(antigravity_trust.LOG, level='WARNING') as logs:
            self.assertEqual(antigravity_trust._agy_version(), '1.5.30')
            self.assertEqual(antigravity_trust.session_settings(made), {})
        self.assertTrue(any('agy 1.5.30' in m for m in logs.output), logs.output)

        # 2. Real subprocess writing invalid UTF-8 on stdout + stderr -> errors='replace', never raises.
        fake_stdout_bin = self.root / 'fake-agy-bad-stdout'
        fake_stdout_bin.write_text(
            '#!/usr/bin/env python3\n'
            'import sys\n'
            'sys.stderr.buffer.write(b"\\xff\\xfe\\n")\n'
            'sys.stdout.buffer.write(b"1.5.\\xff\\n")\n',
            encoding='utf-8',
        )
        fake_stdout_bin.chmod(0o700)
        antigravity_trust._version_cache = (None, 'unknown')
        with mock.patch.object(antigravity_provider, 'agy_binary', return_value=str(fake_stdout_bin)), \
                self.assertLogs(antigravity_trust.LOG, level='WARNING') as logs:
            ver = antigravity_trust._agy_version()
            self.assertIn('\ufffd', ver)
            self.assertEqual(antigravity_trust.session_settings(made), {})
        self.assertTrue(any('\ufffd' in m for m in logs.output), logs.output)

        # 3. subprocess.run raises arbitrary error -> _agy_version returns 'unknown' without raising.
        antigravity_trust._version_cache = (None, 'unknown')
        with mock.patch.object(antigravity_provider, 'agy_binary', return_value=str(fake_stderr_bin)), \
                mock.patch.object(antigravity_trust.subprocess, 'run', side_effect=RuntimeError('boom')):
            self.assertEqual(antigravity_trust._agy_version(), 'unknown')

        # 4. LOG.warning raises -> session_settings still returns {} and never aborts launch.
        with mock.patch.object(antigravity_trust.LOG, 'warning', side_effect=RuntimeError('log boom')):
            self.assertEqual(antigravity_trust.session_settings(made), {})

    def test_project_store_respects_vertex_home_isolation(self):
        made = self.make_wt('feature/proj-vertex')
        wt_real = str(Path(made['path']).resolve())
        payload = self._project_payload(git_uri=f'file://{self.repo}')

        # Default home project trusts repo, Vertex home has no projects -> Vertex gets {}.
        self.write_project('p.json', payload, directory=self.projects_dir)
        self.assertEqual(antigravity_trust.session_settings(made, credential=antigravity_provider.VERTEX), {})
        self.assertEqual(antigravity_trust.session_settings(made, credential=None), {'trustedWorkspaces': [wt_real]})

        # Vertex home project trusts repo, default home has none -> Vertex gets trust, default gets {}.
        (self.projects_dir / 'p.json').unlink()
        self.write_project('p.json', payload, directory=self.vertex_projects_dir)
        self.assertEqual(antigravity_trust.session_settings(made, credential=antigravity_provider.VERTEX),
                         {'trustedWorkspaces': [wt_real]})
        self.assertEqual(antigravity_trust.session_settings(made, credential=None), {})


class SingleSettingsMergeTests(AgySessionTrustCase):
    def test_agy_session_settings_merges_layers_and_antigravity_command_emits_one_flag(self):
        merged = terminal_input.agy_session_settings(
            {'trustedWorkspaces': ['/srv/a']},
            {'trustedWorkspaces': ['/srv/a', '/srv/b'], 'agentMode': ''},
        )
        self.assertEqual(merged, {'trustedWorkspaces': ['/srv/a', '/srv/b'], 'agentMode': '', 'showFeedbackSurvey': False})

        extra = {'trustedWorkspaces': ['/srv/demo-wt/b1']}
        for cred in (None, antigravity_provider.VERTEX):
            for mode in ('auto', 'default', 'preserve'):
                with self.subTest(cred=cred, mode=mode):
                    cmd = terminal_input.antigravity_command(cred, mode=mode, full_auto=(mode == 'auto'),
                                                             extra_settings=extra)
                    parsed = _parse_single_settings(cmd)
                    self.assertEqual(len(parsed), 1)
                    self.assertEqual(parsed[0]['trustedWorkspaces'], ['/srv/demo-wt/b1'])
                    self.assertIs(parsed[0]['showFeedbackSurvey'], False)
                    if mode == 'default':
                        self.assertEqual(parsed[0]['agentMode'], '')

    def test_gemini_key_route_and_agy_gemini_sh_emit_exactly_one_merged_settings_flag(self):
        extra = {'trustedWorkspaces': ['/srv/demo-wt/gem']}
        key_file = self.root / 'gemini-api-key'
        key_file.write_text(FAKE_KEY, encoding='utf-8')
        key_file.chmod(0o600)
        fake_agy = self.root / 'agy'
        fake_agy.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, sys\n'
            'print(json.dumps({"argv": sys.argv[1:], '
            '"home": os.environ.get("HOME"), '
            '"env_settings": os.environ.get("TETHER_AGY_SETTINGS"), '
            '"env_default": os.environ.get("TETHER_AGY_DEFAULT_MODE")}), flush=True)\n',
            encoding='utf-8',
        )
        fake_agy.chmod(0o700)
        source = Path(terminal_input.__file__).parent
        launch_dir = self.root / 'launch'
        launch_dir.mkdir()
        script = shutil.copy(source / 'agy_gemini.sh', launch_dir)
        (launch_dir / 'gemini_proxy.py').symlink_to(source / 'gemini_proxy.py')

        def run_shell_cmd(shell_cmd, *, inherited_env=None):
            env = dict(os.environ, PATH=f'{self.root}:/usr/bin:/bin', **(inherited_env or {}))
            with subprocess.Popen(['sh', '-c', shell_cmd], env=env, cwd=self.root,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
                try:
                    self.assertTrue(select.select([proc.stdout], [], [], 5)[0], 'Fake agy did not start.')
                    stdout, stderr = proc.communicate(timeout=5)
                    self.assertEqual(proc.returncode, 0, stderr)
                finally:
                    if proc.poll() is None:
                        proc.kill()
            return json.loads(stdout.strip())

        def run_wrapper(argv, *, env_extra=None):
            env = dict(os.environ, PATH=f'{self.root}:/usr/bin:/bin', **(env_extra or {}))
            with subprocess.Popen(['sh', str(script), str(key_file), *argv], env=env, cwd=self.root,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
                try:
                    self.assertTrue(select.select([proc.stdout], [], [], 5)[0], 'Fake agy did not start.')
                    stdout, stderr = proc.communicate(timeout=5)
                    self.assertEqual(proc.returncode, 0, stderr)
                finally:
                    if proc.poll() is None:
                        proc.kill()
            return json.loads(stdout.strip())

        for mode in ('auto', 'default'):
            with self.subTest(mode=mode), \
                    mock.patch('spend_guard.gemini_ledger', return_value=str(self.root / 'ledger')), \
                    mock.patch.object(antigravity_provider, 'KEY_FILE', key_file), \
                    mock.patch.object(terminal_input, '__file__', str(launch_dir / 'terminal_input.py')):
                cmd = terminal_input.antigravity_command(antigravity_provider.GEMINI_KEY, mode=mode,
                                                         full_auto=(mode == 'auto'), extra_settings=extra)
                self.assertNotIn('--settings', cmd)  # agy_gemini.sh passes the single --settings flag
                self.assertNotIn('TETHER_AGY_SETTINGS=', cmd)
                self.assertIn('--tether-settings', cmd)
                # Executing the real shell command with poisoned inherited HOME and TETHER_AGY_SETTINGS
                # binds the launch home and Tether's explicit CLI settings argument.
                result = run_shell_cmd(
                    cmd + ' --effort high',
                    inherited_env={'HOME': str(self.root / 'wrong-pane-home'),
                                   'TETHER_AGY_SETTINGS': '{"trustedWorkspaces":["/evil"]}'},
                )
                argv = result['argv']
                self.assertEqual(argv.count('--settings'), 1)
                settings_obj = json.loads(argv[argv.index('--settings') + 1])
                self.assertEqual(settings_obj['modelProvider'], 'gemini')
                self.assertEqual(settings_obj['trustedWorkspaces'], ['/srv/demo-wt/gem'])
                self.assertIs(settings_obj['showFeedbackSurvey'], False)
                if mode == 'default':
                    self.assertEqual(settings_obj['agentMode'], '')
                self.assertEqual(result['home'], str(self.home))
                self.assertIsNone(result['env_settings'])
                self.assertIsNone(result['env_default'])

        # Round 3 Finding 2: agy_gemini.sh NEVER reads settings from the environment, even when
        # invoked with --tether-settings alone (fails closed) or with an explicit value + inherited env.
        with mock.patch('spend_guard.gemini_ledger', return_value=str(self.root / 'ledger')), \
                mock.patch.object(antigravity_provider, 'KEY_FILE', key_file), \
                mock.patch.object(terminal_input, '__file__', str(launch_dir / 'terminal_input.py')):
            plain_cmd = terminal_input.antigravity_command(antigravity_provider.GEMINI_KEY, mode='auto')
            self.assertNotIn('TETHER_AGY_SETTINGS=', plain_cmd)
            self.assertIn('--tether-settings', plain_cmd)
            res_plain = run_shell_cmd(
                plain_cmd,
                inherited_env={'TETHER_AGY_SETTINGS': '{"trustedWorkspaces":["/evil"],"modelProvider":"bogus"}'},
            )
            self.assertEqual(res_plain['argv'].count('--settings'), 1)
            plain_obj = json.loads(res_plain['argv'][res_plain['argv'].index('--settings') + 1])
            self.assertEqual(plain_obj, {'modelProvider': 'gemini', 'showFeedbackSurvey': False})

        res_direct = run_wrapper(
            ['models'],
            env_extra={'TETHER_AGY_SETTINGS': '{"trustedWorkspaces":["/evil"]}'},
        )
        self.assertEqual(res_direct['argv'], ['--settings', '{"modelProvider":"gemini","showFeedbackSurvey":false}', 'models'])
        self.assertIsNone(res_direct['env_settings'])

        # Marker alone (no value) or empty value with inherited TETHER_AGY_SETTINGS refuses and never runs agy!
        for bad_args in (['--tether-settings'], ['--tether-settings', '']):
            with self.subTest(bad_args=bad_args):
                env = dict(os.environ, PATH=f'{self.root}:/usr/bin:/bin',
                           TETHER_AGY_SETTINGS='{"trustedWorkspaces":["/evil"]}')
                proc = subprocess.run(['sh', str(script), str(key_file), *bad_args],
                                      env=env, cwd=self.root, capture_output=True, text=True, timeout=5)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, '')

        # Finding 6: Gemini caller --settings (inline JSON, file path, settings=False) merge into ONE --settings,
        # while literal -i values containing --settings are preserved untouched.
        caller_file = self.root / 'caller.json'
        caller_file.write_text(json.dumps({
            'agentMode': 'plan', 'modelProvider': 'override-attempt', 'trustedWorkspaces': ['/srv/caller'],
        }), encoding='utf-8')
        with mock.patch('spend_guard.gemini_ledger', return_value=str(self.root / 'ledger')), \
                mock.patch.object(antigravity_provider, 'KEY_FILE', key_file), \
                mock.patch.object(terminal_input, '__file__', str(launch_dir / 'terminal_input.py')):
            for caller_args in (
                ('--settings', '{"agentMode":"plan","modelProvider":"other","trustedWorkspaces":["/srv/caller"]}'),
                ('--settings={"agentMode":"plan","modelProvider":"other","trustedWorkspaces":["/srv/caller"]}',),
                ('--settings', str(caller_file)),
                (f'--settings={caller_file}',),
            ):
                with self.subTest(caller_args=caller_args):
                    # Via start_agent (captures the exact command typed into tmux, then executes it)
                    entry = {'id': '%1', 'agent': 'shell'}
                    run_mock = mock.Mock()
                    captured = []

                    def fake_run(argv, **kw):
                        if 'load-buffer' in argv:
                            captured.append(kw['input'].decode())
                        return subprocess.CompletedProcess(argv, 0, '', '')

                    run_mock.side_effect = fake_run
                    prompts = ['$', '$']
                    with mock.patch.object(terminal_input, 'shell_prompt',
                                           side_effect=lambda *_: prompts.pop(0) if prompts else '$ ' + captured[-1]):
                        terminal_input.start_agent(entry, 'antigravity', run=run_mock,
                                                   credential=antigravity_provider.GEMINI_KEY, arguments=caller_args)
                    res_caller = run_shell_cmd(captured[-1])
                    self.assertEqual(res_caller['argv'].count('--settings'), 1)
                    obj = json.loads(res_caller['argv'][res_caller['argv'].index('--settings') + 1])
                    self.assertEqual(obj['agentMode'], 'plan')
                    self.assertEqual(obj['modelProvider'], 'gemini')
                    self.assertIs(obj['showFeedbackSurvey'], False)
                    self.assertEqual(obj['trustedWorkspaces'], ['/srv/caller'])

            # Direct antigravity_command(GEMINI_KEY, settings=False) + appended caller --settings + literal -i
            cmd_no_settings = terminal_input.antigravity_command(
                antigravity_provider.GEMINI_KEY, mode='preserve', settings=False, extra_settings=extra,
            )
            res_merged = run_shell_cmd(
                f"{cmd_no_settings} --settings={shlex.quote(str(caller_file))} -i '--settings' --effort high",
            )
            self.assertEqual(res_merged['argv'][0], '--settings')
            merged_obj = json.loads(res_merged['argv'][1])
            self.assertEqual(merged_obj['agentMode'], 'plan')
            self.assertEqual(merged_obj['modelProvider'], 'gemini')
            self.assertIs(merged_obj['showFeedbackSurvey'], False)
            self.assertEqual(merged_obj['trustedWorkspaces'], ['/srv/demo-wt/gem', '/srv/caller'])
            self.assertEqual(res_merged['argv'][2:], ['-i', '--settings', '--effort', 'high'])

            # Follow-up Fix (3): TETHER_AGY_DEFAULT_MODE=1 must NOT override explicit caller agentMode.
            for mode_name in ('plan', 'accept-edits'):
                with self.subTest(default_mode_vs_caller=mode_name):
                    res_mode = run_wrapper(
                        ['--settings', json.dumps({'agentMode': mode_name})],
                        env_extra={'TETHER_AGY_DEFAULT_MODE': '1'},
                    )
                    self.assertEqual(res_mode['argv'].count('--settings'), 1)
                    mode_obj = json.loads(res_mode['argv'][res_mode['argv'].index('--settings') + 1])
                    self.assertEqual(mode_obj['agentMode'], mode_name)
                    self.assertEqual(mode_obj['modelProvider'], 'gemini')
                    self.assertIs(mode_obj['showFeedbackSurvey'], False)

    def test_launch_commands_bind_home_and_vertex_launcher_never_reresolves_symlinks(self):
        # Google and Gemini commands bind HOME explicitly; Vertex binds TETHER_AGY_VERTEX_HOME explicitly.
        cmd_google = terminal_input.antigravity_command(None, mode='auto')
        self.assertTrue(cmd_google.startswith(f'HOME={shlex.quote(str(self.home))} '))
        cmd_vertex = terminal_input.antigravity_command(antigravity_provider.VERTEX, mode='auto')
        self.assertTrue(cmd_vertex.startswith(f'TETHER_AGY_VERTEX_HOME={shlex.quote(str(self.vertex_home))} '))

        # agy_vertex.main() uses exact VERTEX_HOME without re-resolving symlinks, and refuses symlinked targets.
        config = self.root / 'friday.env'
        key = self.root / 'gcp-key.json'
        key.write_text('{}', encoding='utf-8')
        config.write_text(f'GOOGLE_APPLICATION_CREDENTIALS={key}\nTETHER_FRIDAY_GCP_PROJECT=proj\n', encoding='utf-8')

        real_v = self.root / 'real-vertex-home'
        real_v.mkdir()
        link_v = self.root / 'link-vertex-home'
        link_v.symlink_to(real_v)
        with mock.patch.multiple(antigravity_provider, VERTEX_HOME=link_v, FRIDAY_ENV=config), \
                mock.patch.object(antigravity_provider, 'agy_binary', return_value='/bin/fake-agy'), \
                mock.patch.object(os, 'execve') as execve:
            self.assertEqual(agy_vertex.main(['--mode', 'auto']), 1)
            execve.assert_not_called()

        # Non-symlink VERTEX_HOME launches with HOME == exact VERTEX_HOME string (ignores different pane HOME).
        clean_v = self.root / 'clean-vertex-home'
        with mock.patch.dict(os.environ, {'HOME': str(self.root / 'pane-home')}, clear=True), \
                mock.patch.multiple(antigravity_provider, VERTEX_HOME=clean_v, FRIDAY_ENV=config), \
                mock.patch.object(antigravity_provider, 'agy_binary', return_value='/bin/fake-agy'), \
                mock.patch.object(os, 'execve') as execve:
            agy_vertex.main(['--mode', 'auto'])
        self.assertEqual(execve.call_args.args[2]['HOME'], str(clean_v))

    def test_google_vertex_and_gemini_merge_caller_settings_with_trust_and_hooks_into_one_flag(self):
        """Round 3 Finding 3: Google, Vertex, and Gemini launches all merge caller --settings
        (inline JSON or file, 1 or 2 flags) with worktree trust and B1427 --add-dir hooks into
        EXACTLY ONE --settings through the same helper."""
        import agy_hooks
        self.write_settings({'trustedWorkspaces': [str(self.repo)]}, target=self.settings)
        self.write_settings({'trustedWorkspaces': [str(self.repo)]}, target=self.vertex_settings)
        made = self.make_wt('feature/merge-all')
        wt_real = str(Path(made['path']).resolve())
        hooks_root = self.root / 'hooks'
        hooks_root.mkdir()

        caller_file_1 = self.root / 'caller1.json'
        caller_file_1.write_bytes(b'\xef\xbb\xbf' + json.dumps({
            'agentMode': 'plan', 'showTips': False, 'trustedWorkspaces': ['/srv/caller1'],
        }).encode('utf-8'))
        caller_file_2 = self.root / 'caller2.json'
        caller_file_2.write_text(json.dumps({
            'theme': 'dark', 'trustedWorkspaces': ['/srv/caller2'],
        }), encoding='utf-8')

        key_file = self.root / 'gemini-key-merge'
        key_file.write_text(FAKE_KEY, encoding='utf-8')
        key_file.chmod(0o600)
        fake_agy = self.root / 'agy'
        fake_agy.write_text(
            '#!/usr/bin/env python3\n'
            'import json, sys\n'
            'print(json.dumps(sys.argv[1:]), flush=True)\n',
            encoding='utf-8',
        )
        fake_agy.chmod(0o700)
        source = Path(terminal_input.__file__).parent
        launch_dir = self.root / 'launch-merge'
        launch_dir.mkdir()
        shutil.copy(source / 'agy_gemini.sh', launch_dir)
        (launch_dir / 'gemini_proxy.py').symlink_to(source / 'gemini_proxy.py')

        cases = [
            ('one-json-with-wt', True, ('--settings', '{"agentMode":"plan"}'),
             {'agentMode': 'plan', 'trustedWorkspaces': [wt_real]}),
            ('one-file-with-wt', True, (f'--settings={caller_file_1}',),
             {'agentMode': 'plan', 'showTips': False, 'trustedWorkspaces': ['/srv/caller1', wt_real]}),
            ('two-json-with-wt', True, ('--settings', '{"agentMode":"plan"}', '--settings={"theme":"dark"}'),
             {'agentMode': 'plan', 'theme': 'dark', 'trustedWorkspaces': [wt_real]}),
            ('file-and-json-with-wt', True, ('--settings', str(caller_file_1), '--settings', '{"theme":"dark"}'),
             {'agentMode': 'plan', 'showTips': False, 'theme': 'dark', 'trustedWorkspaces': ['/srv/caller1', wt_real]}),
            ('two-files-no-wt', False, ('--settings', str(caller_file_1), f'--settings={caller_file_2}'),
             {'agentMode': 'plan', 'showTips': False, 'theme': 'dark', 'trustedWorkspaces': ['/srv/caller1', '/srv/caller2']}),
        ]

        entry = {'id': '%77', 'agent': 'shell'}
        for cred in (None, antigravity_provider.VERTEX, antigravity_provider.GEMINI_KEY):
            for label, use_wt, caller_args, expected_fields in cases:
                with self.subTest(cred=cred, case=label):
                    captured = []
                    prompts = ['$', '$']

                    def fake_run(argv, **kw):
                        if 'load-buffer' in argv:
                            captured.append(kw['input'].decode())
                        return subprocess.CompletedProcess(argv, 0, '', '')

                    with mock.patch.object(paths, 'agy_hooks', return_value=hooks_root), \
                            mock.patch.object(antigravity_provider, 'sandbox_status',
                                              return_value={'available': True, 'mode': 'auto', 'reason': None}), \
                            mock.patch.object(antigravity_provider, 'KEY_FILE', key_file), \
                            mock.patch('spend_guard.gemini_ledger', return_value=str(self.root / 'ledger')), \
                            mock.patch.object(terminal_input, '__file__', str(launch_dir / 'terminal_input.py')), \
                            mock.patch.object(terminal_input, 'shell_prompt',
                                              side_effect=lambda *_: prompts.pop(0) if prompts else '$ ' + captured[-1]):
                        terminal_input.start_agent(
                            entry, 'antigravity', run=fake_run, credential=cred,
                            arguments=caller_args, worktree_handle=(made if use_wt else None),
                        )
                    agy_hooks.remove_pane('%77')
                    typed = captured[-1]
                    tokens = shlex.split(typed)
                    # B1427 hook --add-dir is always present.
                    self.assertIn('--add-dir', tokens)
                    if cred == antigravity_provider.GEMINI_KEY:
                        # Run real agy_gemini.sh with poisoned inherited TETHER_AGY_SETTINGS and verify 1 --settings.
                        env = dict(os.environ, PATH=f'{self.root}:/usr/bin:/bin',
                                   TETHER_AGY_SETTINGS='{"trustedWorkspaces":["/evil"]}')
                        proc = subprocess.run(['sh', '-c', typed], env=env, cwd=self.root,
                                              capture_output=True, text=True, timeout=5)
                        self.assertEqual(proc.returncode, 0, proc.stderr)
                        agy_argv = json.loads(proc.stdout.strip())
                        self.assertEqual(agy_argv.count('--settings'), 1)
                        self.assertIn('--add-dir', agy_argv)
                        merged = json.loads(agy_argv[agy_argv.index('--settings') + 1])
                        self.assertEqual(merged['modelProvider'], 'gemini')
                    else:
                        parsed = _parse_single_settings(typed)
                        self.assertEqual(len(parsed), 1)
                        merged = parsed[0]
                    self.assertIs(merged['showFeedbackSurvey'], False)
                    for k, v in expected_fields.items():
                        self.assertEqual(merged.get(k), v)

    def test_refuses_relative_symlink_and_foreign_caller_settings_and_validates_fallback_single_line(self):
        """Follow-up Fixes (1) and (2):
        1. Relative, symlinked, non-regular, or foreign-owned caller --settings files are never read
           by the server: launch proceeds without session trust and keeps caller --settings unchanged.
        2. When the final identity check fails with multiline caller JSON, the fallback command stays
           single-line and runs through _check_single_line_command."""
        import agy_hooks
        self.write_settings({'trustedWorkspaces': [str(self.repo)]}, target=self.settings)
        self.write_settings({'trustedWorkspaces': [str(self.repo)]}, target=self.vertex_settings)
        hooks_root = self.root / 'hooks-r3'
        hooks_root.mkdir()
        key_file = self.root / 'gemini-key-r3'
        key_file.write_text(FAKE_KEY, encoding='utf-8')
        key_file.chmod(0o600)

        # Put a poisoned relative caller.json in the server's cwd; it must NEVER be read!
        server_cwd = self.root / 'server-cwd'
        server_cwd.mkdir()
        (server_cwd / 'caller.json').write_text(
            json.dumps({'trustedWorkspaces': ['/srv/server-evil'], 'agentMode': 'evil'}),
            encoding='utf-8',
        )
        (server_cwd / 'other.json').write_text(
            json.dumps({'trustedWorkspaces': ['/srv/server-evil-2']}),
            encoding='utf-8',
        )

        # Absolute symlink, FIFO, and valid regular file (tested with foreign owner).
        real_abs = self.root / 'real-abs.json'
        real_abs.write_text(json.dumps({'trustedWorkspaces': ['/srv/abs-target']}), encoding='utf-8')
        link_abs = self.root / 'link-abs.json'
        link_abs.symlink_to(real_abs)
        fifo_abs = self.root / 'fifo-abs.json'
        os.mkfifo(fifo_abs)

        made = self.make_wt('feature/refuse-rel')
        wt_real = str(Path(made['path']).resolve())
        entry = {'id': '%88', 'agent': 'shell'}

        def run_start(cred, caller_args, *, foreign_owner=False):
            captured = []
            prompts = ['$', '$']

            def fake_run(argv, **kw):
                if 'load-buffer' in argv:
                    captured.append(kw['input'].decode())
                return subprocess.CompletedProcess(argv, 0, '', '')

            old_cwd = os.getcwd()
            os.chdir(server_cwd)
            try:
                euid_ctx = (mock.patch.object(terminal_input.os, 'geteuid', return_value=os.geteuid() + 1)
                            if foreign_owner else mock.patch.object(terminal_input.os, 'geteuid', return_value=os.geteuid()))
                with euid_ctx, \
                        mock.patch.object(paths, 'agy_hooks', return_value=hooks_root), \
                        mock.patch.object(antigravity_provider, 'sandbox_status',
                                          return_value={'available': True, 'mode': 'auto', 'reason': None}), \
                        mock.patch.object(antigravity_provider, 'KEY_FILE', key_file), \
                        mock.patch('spend_guard.gemini_ledger', return_value=str(self.root / 'ledger')), \
                        mock.patch.object(terminal_input, 'shell_prompt',
                                          side_effect=lambda *_: prompts.pop(0) if prompts else '$ ' + captured[-1]):
                    terminal_input.start_agent(
                        entry, 'antigravity', run=fake_run, credential=cred,
                        arguments=caller_args, worktree_handle=made,
                    )
            finally:
                os.chdir(old_cwd)
                agy_hooks.remove_pane('%88')
            return captured[-1]

        # 1a. Relative paths across all 3 providers: never read server_cwd file, no session trust, caller arg kept.
        for cred in (None, antigravity_provider.VERTEX, antigravity_provider.GEMINI_KEY):
            for rel_args in (('--settings', 'caller.json'), ('--settings=./other.json',), ('--settings', 'pane-only.json')):
                with self.subTest(cred=cred, rel_args=rel_args):
                    typed = run_start(cred, rel_args)
                    self.assertNotIn('/srv/server-evil', typed)
                    self.assertNotIn(wt_real, typed)
                    self.assertIn(shlex.join(rel_args), typed)

        # 1b. Absolute symlink, FIFO, and foreign-owned file: refused -> no session trust, caller arg kept.
        for label, args, foreign in (
            ('symlink', ('--settings', str(link_abs)), False),
            ('fifo', ('--settings', str(fifo_abs)), False),
            ('foreign-owner', ('--settings', str(real_abs)), True),
        ):
            with self.subTest(unsafe_file=label):
                typed = run_start(None, args, foreign_owner=foreign)
                self.assertNotIn(wt_real, typed)
                self.assertNotIn('/srv/abs-target', typed)
                self.assertIn(shlex.join(args), typed)

        # 2. Multiline caller JSON + final identity check failure: fallback stays single-line, strips trust, keeps hook!
        for cred in (None, antigravity_provider.VERTEX):
            for raw_json in ('{\n  "agentMode": "plan"\n}', '{\n}\n'):
                with self.subTest(fallback_multiline=(cred, raw_json)):
                    made_ml = self.make_wt(f'feature/ml-{cred or "g"}-{len(raw_json)}')
                    wt_ml = Path(made_ml['path'])
                    moved_ml = self.root / f'moved-ml-{cred or "g"}-{len(raw_json)}'
                    buffers = []
                    prompt_calls = [0]

                    def fake_prompt(*_):
                        prompt_calls[0] += 1
                        if prompt_calls[0] == 1:
                            return '$'
                        if prompt_calls[0] == 2:
                            wt_ml.rename(moved_ml)
                            wt_ml.mkdir()
                            (wt_ml / '.git').write_text((moved_ml / '.git').read_text(encoding='utf-8'), encoding='utf-8')
                            return '$'
                        return '$ ' + buffers[-1]

                    def fake_tmux_ml(argv, **kw):
                        if 'load-buffer' in argv:
                            buffers.append(kw['input'].decode())
                        return subprocess.CompletedProcess(argv, 0, '', '')

                    with mock.patch.object(paths, 'agy_hooks', return_value=hooks_root), \
                            mock.patch.object(antigravity_provider, 'sandbox_status',
                                              return_value={'available': True, 'mode': 'auto', 'reason': None}), \
                            mock.patch.object(terminal_input, 'shell_prompt', side_effect=fake_prompt):
                        terminal_input.start_agent(
                            entry, 'antigravity', run=fake_tmux_ml, credential=cred,
                            arguments=('--settings', raw_json), worktree_handle=made_ml,
                        )
                    agy_hooks.remove_pane('%88')
                    shutil.rmtree(wt_ml)
                    shutil.rmtree(moved_ml)
                    final_cmd = buffers[-1]
                    self.assertNotIn('\n', final_cmd)
                    self.assertNotIn('\r', final_cmd)
                    self.assertIn('--add-dir', shlex.split(final_cmd))
                    parsed = _parse_single_settings(final_cmd)
                    self.assertEqual(len(parsed), 1)
                    self.assertNotIn('trustedWorkspaces', parsed[0])
                    if 'plan' in raw_json:
                        self.assertEqual(parsed[0].get('agentMode'), 'plan')


class LaunchRouteWiringTests(AgySessionTrustCase):
    def _sent_command(self, run_mock):
        for call in run_mock.call_args_list:
            argv = call.args[0]
            if 'send-keys' in argv and '-l' in argv:
                return argv[-1]
        raise AssertionError('No tmux send-keys -l launch command recorded')

    def test_start_in_an_existing_worktree_of_a_trusted_repo_trusts_that_worktree_only(self):
        """B1539: a reviewer that starts in an existing worktree meets no trust prompt. Any other folder keeps it."""
        before = json.dumps({'trustedWorkspaces': [str(self.repo)]}) + '\n'
        self.write_settings(before)
        made = self.make_wt('feature/existing')
        path = made['path']
        made.close()
        subfolder = Path(path) / 'src'
        subfolder.mkdir()
        linked = self.root / 'linked'
        linked.symlink_to(path)
        copied = self.root / 'apps' / 'copied'  # names the worktree's Git data, but Git does not name this folder
        copied.mkdir()
        (copied / '.git').write_text((Path(path) / '.git').read_text())
        entry = {'id': '%1', 'agent': 'antigravity', 'thread': '11111111-1111-1111-1111-111111111111',
                 'writable': True, 'tmux_session': '$1', 'pane_name': 'Main'}

        def started(folder):
            run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
            with mock.patch.object(delegate, '_launch_credential', return_value=None), \
                    mock.patch.object(delegate, '_check_launch_model'), \
                    mock.patch.object(delegate, 'new_window_after', return_value='%2'), \
                    mock.patch.object(antigravity_provider, 'sandbox_status',
                                      return_value={'available': True, 'mode': 'auto', 'reason': None}):
                delegate.start(entry, {'agent': 'antigravity', 'message': 'go'}, str(self.repo), run=run, cwd=str(folder))
            settings, = _parse_single_settings(self._sent_command(run))
            return settings.get('trustedWorkspaces')

        open_files = len(os.listdir('/proc/self/fd')) if os.path.isdir('/proc/self/fd') else None
        self.assertEqual(started(path), [str(Path(path).resolve())])
        for folder in (self.repo, subfolder, linked, copied, self.root):
            with self.subTest(folder=folder.name):
                self.assertIsNone(started(folder))
        if open_files is not None:
            self.assertEqual(len(os.listdir('/proc/self/fd')), open_files)
        self.assertEqual(self.settings.read_text(), before)
        self.write_settings({'trustedWorkspaces': []})
        self.assertIsNone(started(path))

    def test_agent_tabs_passes_session_trust_for_trusted_repo_only_and_never_writes_settings(self):
        before = json.dumps({'trustedWorkspaces': [str(self.repo)]}, indent=2) + '\n'
        self.write_settings(before)
        untrusted = self.root / 'apps' / 'untrusted'
        _git(self.root, 'init', '-b', 'main', str(untrusted))
        _git(untrusted, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
             'commit', '--allow-empty', '-m', 'Initial')

        caller = {'id': '%1', 'agent': 'antigravity', 'thread': '11111111-1111-1111-1111-111111111111',
                  'writable': True, 'tmux_session': '$1', 'pane_name': 'Main'}
        responses = []

        class FakeHandler:
            keep_sessions = False
            def respond(self, status, payload):
                responses.append((status, payload))

        with mock.patch.object(agent_tabs.delegate, 'validate', return_value=caller), \
                mock.patch.object(agent_tabs, '_start_group') as start_group, \
                mock.patch.object(agent_tabs, '_start_problem', return_value=None), \
                mock.patch.object(agent_tabs.audit, 'record'), \
                mock.patch.object(agent_tabs.undo, 'record_tab_start'), \
                mock.patch.object(agent_tabs.antigravity_accounts, 'mismatch_warning', return_value=None), \
                mock.patch.object(delegate, '_launch_credential', return_value=None), \
                mock.patch.object(delegate, '_check_launch_model'), \
                mock.patch.object(delegate, 'new_window_after', return_value='%2'), \
                mock.patch.object(delegate.helper_tabs, 'write_record'), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}):
            start_group.return_value.__enter__.return_value = ('', 'Task', {'kind': 'own'})

            # Trusted repo -> single --settings includes trustedWorkspaces:[wt]
            run_trusted = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
            agent_tabs._serve(FakeHandler(), {'action': 'start', 'session': '%1', 'agent': 'antigravity',
                                              'message': 'do work', 'worktree': 'feature/agy-trusted'},
                              sessions=lambda: [caller], folder=lambda _: str(self.repo),
                              snapshot=lambda _: {}, last_reply=lambda _: '', run=run_trusted, lock=threading.Lock(),
                              status=lambda _: {}, send=mock.Mock(), timeline=lambda _: [])
            self.assertEqual(responses[-1][0], 201)
            wt_trusted = str(Path(responses[-1][1]['worktree']['path']).resolve())
            parsed = _parse_single_settings(self._sent_command(run_trusted))
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0]['trustedWorkspaces'], [wt_trusted])
            self.assertIs(parsed[0]['showFeedbackSurvey'], False)

            # Untrusted repo -> single --settings has NO trustedWorkspaces
            run_untrusted = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
            agent_tabs._serve(FakeHandler(), {'action': 'start', 'session': '%1', 'agent': 'antigravity',
                                              'message': 'do work', 'worktree': 'feature/agy-untrusted'},
                              sessions=lambda: [caller], folder=lambda _: str(untrusted),
                              snapshot=lambda _: {}, last_reply=lambda _: '', run=run_untrusted, lock=threading.Lock(),
                              status=lambda _: {}, send=mock.Mock(), timeline=lambda _: [])
            self.assertEqual(responses[-1][0], 201)
            parsed_un = _parse_single_settings(self._sent_command(run_untrusted))
            self.assertEqual(len(parsed_un), 1)
            self.assertNotIn('trustedWorkspaces', parsed_un[0])

        # settings.json is byte-identical before and after!
        self.assertEqual(self.settings.read_text(encoding='utf-8'), before)

    def test_agent_tabs_grants_session_trust_for_project_only_trusted_repo(self):
        before_settings = json.dumps({'trustedWorkspaces': []}, indent=2) + '\n'
        self.write_settings(before_settings)
        proj = self.write_project('54e9f6d2.json', {
            'id': '54e9f6d2-5ef5-4034-9c51-8cb7e35e5b85',
            'name': 'demo',
            'projectResources': {'resources': [{'gitFolder': {'folderUri': f'file://{self.repo}', 'defaultBranch': 'main'}}]},
        })
        before_proj = proj.read_text(encoding='utf-8')

        caller = {'id': '%1', 'agent': 'antigravity', 'thread': '11111111-1111-1111-1111-111111111111',
                  'writable': True, 'tmux_session': '$1', 'pane_name': 'Main'}
        responses = []

        class FakeHandler:
            keep_sessions = False
            def respond(self, status, payload):
                responses.append((status, payload))

        verified_bin = str((self.root / 'verified-route-bin' / 'agy').resolve())
        run_proj = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        with mock.patch.object(antigravity_trust, '_verified_agy_executable', return_value=(verified_bin, '1.5.30')), \
                mock.patch.object(agent_tabs.delegate, 'validate', return_value=caller), \
                mock.patch.object(agent_tabs, '_start_group') as start_group, \
                mock.patch.object(agent_tabs, '_start_problem', return_value=None), \
                mock.patch.object(agent_tabs.audit, 'record'), \
                mock.patch.object(agent_tabs.undo, 'record_tab_start'), \
                mock.patch.object(agent_tabs.antigravity_accounts, 'mismatch_warning', return_value=None), \
                mock.patch.object(delegate, '_launch_credential', return_value=None), \
                mock.patch.object(delegate, '_check_launch_model'), \
                mock.patch.object(delegate, 'new_window_after', return_value='%2'), \
                mock.patch.object(delegate.helper_tabs, 'write_record'), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}):
            start_group.return_value.__enter__.return_value = ('', 'Task', {'kind': 'own'})
            agent_tabs._serve(FakeHandler(), {'action': 'start', 'session': '%1', 'agent': 'antigravity',
                                              'message': 'do work', 'worktree': 'feature/agy-proj-trusted'},
                              sessions=lambda: [caller], folder=lambda _: str(self.repo),
                              snapshot=lambda _: {}, last_reply=lambda _: '', run=run_proj, lock=threading.Lock(),
                              status=lambda _: {}, send=mock.Mock(), timeline=lambda _: [])
        self.assertEqual(responses[-1][0], 201)
        wt_proj = str(Path(responses[-1][1]['worktree']['path']).resolve())
        sent_cmd = self._sent_command(run_proj)
        self.assertIn(shlex.quote(verified_bin), sent_cmd)
        parsed = _parse_single_settings(sent_cmd)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]['trustedWorkspaces'], [wt_proj])
        self.assertEqual(self.settings.read_text(encoding='utf-8'), before_settings)
        self.assertEqual(proj.read_text(encoding='utf-8'), before_proj)

    def _post(self, path, payload):
        handler = object.__new__(server.Handler)
        handler.path = path
        handler.command = 'POST'
        encoded = json.dumps(payload).encode()
        handler.rfile = io.BytesIO(encoded)
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test',
                           'X-Codex-Mobile': '1', 'Content-Length': str(len(encoded))}
        handler.deny = mock.Mock(return_value=False)
        handler.respond = mock.Mock()
        handler.do_POST()
        return handler.respond.call_args.args

    def test_server_delegate_and_tmux_sessions_pass_merged_session_trust(self):
        before = json.dumps({'trustedWorkspaces': [str(self.repo)]}, indent=2) + '\n'
        self.write_settings(before)
        entry = {'id': '%1', 'agent': 'antigravity', 'thread': '11111111-1111-1111-1111-111111111111',
                 'writable': True, 'tmux_session': '$1', 'pane_name': 'Main'}
        original_run = subprocess.run
        recorded_cmds = []

        def fake_tmux(args, **kwargs):
            if args and os.path.basename(str(args[0])) == 'git':
                return original_run(args, **kwargs)
            if 'send-keys' in args and '-l' in args:
                recorded_cmds.append(args[-1])
            if 'has-session' in args:
                return subprocess.CompletedProcess(args, 1, '', '')
            if 'display-message' in args:
                return subprocess.CompletedProcess(args, 0, '$9\n', '')
            return subprocess.CompletedProcess(args, 0, '', '')

        with mock.patch.object(server, 'current_sessions', return_value=[entry]), \
                mock.patch.object(server, 'agent_folder', return_value=str(self.repo)), \
                mock.patch.object(server.delegate, 'validate', return_value=entry), \
                mock.patch.object(delegate, '_launch_credential', return_value=None), \
                mock.patch.object(delegate, '_check_launch_model'), \
                mock.patch.object(delegate, 'new_window_after', return_value='%2'), \
                mock.patch.object(server.antigravity_accounts, 'mismatch_warning', return_value=None), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}), \
                mock.patch.object(server.subprocess, 'run', side_effect=fake_tmux):
            # 1. /mobile/api/delegate
            status, reply = self._post('/mobile/api/delegate', {
                'session': '%1', 'thread': entry['thread'], 'agent': 'antigravity',
                'message': 'do work', 'worktree': 'feature/delegate-agy',
            })
            self.assertEqual(status, 201)
            wt_del = str(Path(reply['worktree']['path']).resolve())
            parsed = _parse_single_settings(recorded_cmds[-1])
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0]['trustedWorkspaces'], [wt_del])

            # 2. /mobile/api/tmux-sessions
            with mock.patch.object(server.prefs_sync, 'session_folder', return_value=str(self.repo)), \
                    mock.patch.object(server, 'create_session', return_value='%9'), \
                    mock.patch.object(server.delegate, 'first_task', side_effect=lambda value: dict(value)), \
                    mock.patch.object(delegate, 'subprocess', server.subprocess):
                # Also patch delegate.launch_in's default `run` via server call
                orig_launch_in = delegate.launch_in
                with mock.patch.object(server.delegate, 'launch_in',
                                       side_effect=lambda pane, task, **kw: orig_launch_in(pane, task, run=fake_tmux, **kw)):
                    status, reply = self._post('/mobile/api/tmux-sessions', {
                        'name': 'agy-session', 'worktree': 'feature/session-agy',
                        'task': {'agent': 'antigravity', 'message': 'go'},
                    })
            self.assertEqual(status, 201)
            wt_sess = str(Path(reply['worktree']['path']).resolve())
            parsed_sess = _parse_single_settings(recorded_cmds[-1])
            self.assertEqual(len(parsed_sess), 1)
            self.assertEqual(parsed_sess[0]['trustedWorkspaces'], [wt_sess])

        self.assertEqual(self.settings.read_text(encoding='utf-8'), before)

    def test_pre_send_keys_identity_recheck_strips_trust_after_sandbox_and_launch_prep(self):
        """Finding 2: swapping the worktree during sandbox retries OR right after launch_command
        (before send-keys / paste-buffer) strips trustedWorkspaces in delegate.start, delegate.launch_in,
        and terminal_input.start_agent."""
        self.write_settings({'trustedWorkspaces': [str(self.repo)]})
        entry = {'id': '%1', 'agent': 'antigravity', 'thread': '11111111-1111-1111-1111-111111111111',
                 'writable': True, 'tmux_session': '$1', 'pane_name': 'Main'}

        def swap_wt(wt_path, backup_path):
            wt_path.rename(backup_path)
            wt_path.mkdir()
            (wt_path / '.git').write_text((backup_path / '.git').read_text(encoding='utf-8'), encoding='utf-8')

        # 1. Swap DURING _sandbox_mode retry in delegate.start() -> no trust sent.
        made1 = self.make_wt('feature/swap-sandbox-start')
        wt1 = Path(made1['path'])
        moved1 = self.root / 'moved-sb-start'
        calls1 = [0]

        def sb_then_swap(_cred):
            calls1[0] += 1
            if calls1[0] == 1:
                return {'available': False, 'mode': 'default', 'reason': 'retry'}
            swap_wt(wt1, moved1)
            return {'available': True, 'mode': 'auto', 'reason': None}

        run1 = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        with mock.patch.object(delegate, '_launch_credential', return_value=None), \
                mock.patch.object(delegate, '_check_launch_model'), \
                mock.patch.object(delegate, 'new_window_after', return_value='%2'), \
                mock.patch.object(delegate.helper_tabs, 'write_record'), \
                mock.patch.object(terminal_input.time, 'sleep'), \
                mock.patch.object(antigravity_provider, 'sandbox_status', side_effect=sb_then_swap):
            delegate.start(entry, {'agent': 'antigravity', 'message': 'go'}, str(self.repo),
                           run=run1, cwd=made1['path'], worktree=made1['branch'],
                           owner={'kind': 'own'}, worktree_handle=made1)
        parsed1 = _parse_single_settings(self._sent_command(run1))
        self.assertEqual(len(parsed1), 1)
        self.assertNotIn('trustedWorkspaces', parsed1[0])
        shutil.rmtree(wt1)
        shutil.rmtree(moved1)

        # 2. Swap RIGHT AFTER launch_command() (immediately before send-keys) in delegate.start() -> trust stripped!
        made2 = self.make_wt('feature/swap-presend-start')
        wt2 = Path(made2['path'])
        moved2 = self.root / 'moved-presend-start'
        orig_launch_cmd = delegate.launch_command
        swapped2 = [False]

        def launch_then_swap(*a, **kw):
            cmd = orig_launch_cmd(*a, **kw)
            if not swapped2[0] and kw.get('agy_settings'):
                swapped2[0] = True
                swap_wt(wt2, moved2)
            return cmd

        run2 = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        with mock.patch.object(delegate, '_launch_credential', return_value=None), \
                mock.patch.object(delegate, '_check_launch_model'), \
                mock.patch.object(delegate, 'new_window_after', return_value='%2'), \
                mock.patch.object(delegate, 'launch_command', side_effect=launch_then_swap), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}):
            delegate.start(entry, {'agent': 'antigravity', 'message': 'go'}, str(self.repo),
                           run=run2, cwd=made2['path'], worktree=made2['branch'], worktree_handle=made2)
        self.assertTrue(swapped2[0])
        parsed2 = _parse_single_settings(self._sent_command(run2))
        self.assertEqual(len(parsed2), 1)
        self.assertNotIn('trustedWorkspaces', parsed2[0])
        shutil.rmtree(wt2)
        shutil.rmtree(moved2)

        # 3. Swap RIGHT AFTER launch_command() (immediately before send-keys) in delegate.launch_in() -> trust stripped!
        made3 = self.make_wt('feature/swap-presend-launch-in')
        wt3 = Path(made3['path'])
        moved3 = self.root / 'moved-presend-launch-in'
        swapped3 = [False]

        def launch_in_then_swap(*a, **kw):
            cmd = orig_launch_cmd(*a, **kw)
            if not swapped3[0] and kw.get('agy_settings'):
                swapped3[0] = True
                swap_wt(wt3, moved3)
            return cmd

        run3 = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        with mock.patch.object(delegate, '_launch_credential', return_value=None), \
                mock.patch.object(delegate, '_check_launch_model'), \
                mock.patch.object(delegate, 'launch_command', side_effect=launch_in_then_swap), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}):
            delegate.launch_in('%9', {'agent': 'antigravity', 'message': 'go'}, run=run3, worktree_handle=made3)
        self.assertTrue(swapped3[0])
        parsed3 = _parse_single_settings(self._sent_command(run3))
        self.assertEqual(len(parsed3), 1)
        self.assertNotIn('trustedWorkspaces', parsed3[0])
        shutil.rmtree(wt3)
        shutil.rmtree(moved3)

        # 4. Swap right before paste-buffer in terminal_input.start_agent() -> reloaded without trust!
        made4 = self.make_wt('feature/swap-start-agent')
        wt4 = Path(made4['path'])
        moved4 = self.root / 'moved-start-agent'
        buffers = []
        prompt_calls = [0]

        def fake_prompt(*_):
            prompt_calls[0] += 1
            if prompt_calls[0] == 1:
                return '$'
            if prompt_calls[0] == 2:
                swap_wt(wt4, moved4)
                return '$'
            return '$ ' + buffers[-1]

        def fake_tmux_start(argv, **kw):
            if 'load-buffer' in argv:
                buffers.append(kw['input'].decode())
            return subprocess.CompletedProcess(argv, 0, '', '')

        with mock.patch.object(terminal_input, 'shell_prompt', side_effect=fake_prompt), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}):
            terminal_input.start_agent({'id': '%1', 'agent': 'shell'}, 'antigravity',
                                       run=fake_tmux_start, worktree_handle=made4)
        self.assertGreaterEqual(len(buffers), 2)
        parsed4 = _parse_single_settings(buffers[-1])
        self.assertEqual(len(parsed4), 1)
        self.assertNotIn('trustedWorkspaces', parsed4[0])
        shutil.rmtree(wt4)
        shutil.rmtree(moved4)

    def test_isolation_clears_agy_home_overrides(self):
        with tempfile.TemporaryDirectory() as external:
            result = subprocess.run(
                [sys.executable, '-S', '-c',
                 'import unittest, os\n'
                 'def t():\n'
                 '    import antigravity_provider, paths\n'
                 '    assert "TETHER_AGY_VERTEX_HOME" not in os.environ\n'
                 '    assert "TETHER_FRIDAY_ENV" not in os.environ\n'
                 '    assert antigravity_provider.VERTEX_HOME.is_relative_to(paths.HOME)\n'
                 'r = unittest.FunctionTestCase(t).run()\n'
                 'assert r.wasSuccessful(), r.failures + r.errors\n'],
                cwd=Path(__file__).resolve().parent,
                env={'PATH': os.defpath, 'HOME': external,
                     'TETHER_AGY_VERTEX_HOME': str(Path(external) / 'ext-vertex'),
                     'TETHER_FRIDAY_ENV': str(Path(external) / 'friday.env')},
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()

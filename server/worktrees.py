"""Create worktrees for new tabs, without ever removing user work."""
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import re
import stat
import subprocess

import worktree_deps

CHECK_TIMEOUT = 5
ADD_TIMEOUT = 120


def _git(folder, *args, timeout=CHECK_TIMEOUT):
    env = dict(os.environ)
    for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE'):
        env.pop(key, None)
    env.update(GIT_TERMINAL_PROMPT='0', LC_ALL='C')
    return subprocess.run(['git', '-C', str(folder), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, env=env, timeout=timeout)


def slug(branch):
    return re.sub(r'[^A-Za-z0-9._-]+', '-', branch).strip('-.')


def info(folder):
    try:
        inside = _git(folder, 'rev-parse', '--is-inside-work-tree')
        if inside.returncode or inside.stdout.strip() != 'true':
            return None
        result = _git(folder, 'worktree', 'list', '--porcelain')
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    first = result.stdout.split('\n\n', 1)[0].splitlines()
    if 'bare' in first or not first or not first[0].startswith('worktree '):
        return None
    main = Path(first[0][len('worktree '):])
    return {'main': str(main), 'base': str(main.parent / (main.name + '-wt'))}


class Worktree(dict):
    """A worktree dict (`path`; a newly created one also has `branch` and `deps`) that retains an open O_DIRECTORY fd
    and identity metadata (`dir_fd`, `identity`, `main`) until closed by `keeping()` or `close()`."""

    def __init__(self, data, *, dir_fd=None, identity=None, main=None):
        super().__init__(data)
        self.dir_fd = dir_fd
        self.identity = identity
        self.main = main

    def close(self):
        fd = self.dir_fd
        self.dir_fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def __del__(self):
        self.close()


def hold(folder):
    """Hold an existing linked worktree open for the agy trust check (B1539), or None when `folder` is not the root of one.
    antigravity_trust verifies the Git links of the held folder. The caller closes the handle."""
    fd = None
    try:
        if not stat.S_ISREG(os.lstat(os.path.join(folder, '.git')).st_mode):
            return None
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0))
        info = os.fstat(fd)
        if info.st_uid == os.geteuid():
            held, fd = Worktree({'path': str(folder)}, dir_fd=fd, identity=(info.st_dev, info.st_ino)), None
            return held
    except (OSError, TypeError, ValueError):
        pass
    finally:
        if fd is not None:
            os.close(fd)
    return None


def _create_worktree_dir(base, name):
    """Atomically create `base/name` (refusing any pre-existing file, empty dir, or symlink).

    Returns `(base_fd, wt_fd, identity)` with an open O_DIRECTORY|O_NOFOLLOW fd on the newly
    created directory, or `(None, None, None)` when `base` itself is a symlink (atomic mkdir
    still refuses pre-existing paths, while trust will be refused without an identity).
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    if not os.path.lexists(base):
        try:
            os.mkdir(base)
        except FileExistsError:
            pass
    base_fd = wt_fd = None
    try:
        try:
            base_fd = os.open(base, flags)
        except OSError as exc:
            # Linux returns ENOTDIR (macOS returns ELOOP) for O_DIRECTORY|O_NOFOLLOW on a symlink.
            if not os.path.islink(base):
                raise ValueError(f'{base} is not a folder.') from exc
            try:
                os.mkdir(base / name)
            except FileExistsError as exists_exc:
                raise ValueError(f'{base / name} already exists.') from exists_exc
            return None, None, None
        try:
            os.mkdir(name, dir_fd=base_fd)
        except FileExistsError as exists_exc:
            raise ValueError(f'{base / name} already exists.') from exists_exc
        try:
            wt_fd = os.open(name, flags, dir_fd=base_fd)
            info = os.fstat(wt_fd)
            if info.st_uid != os.geteuid() or os.listdir(wt_fd):
                os.close(wt_fd)
                wt_fd = None
                return base_fd, None, None
            return base_fd, wt_fd, (info.st_dev, info.st_ino)
        except OSError:
            if wt_fd is not None:
                try:
                    os.close(wt_fd)
                except OSError:
                    pass
            return base_fd, None, None
    except BaseException:
        for fd in (wt_fd, base_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        raise


def _same_worktree_dir(base_fd, name, dir_fd, identity):
    """True only when `base_fd/name` (without following symlinks) still resolves to `dir_fd` / `identity`."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    reopened = None
    try:
        held = os.fstat(dir_fd)
        if held.st_nlink <= 0 or (held.st_dev, held.st_ino) != identity:
            return False
        reopened = os.open(name, flags, dir_fd=base_fd)
        current = os.fstat(reopened)
        return (current.st_dev, current.st_ino) == identity
    except OSError:
        return False
    finally:
        if reopened is not None:
            try:
                os.close(reopened)
            except OSError:
                pass


def create(folder, branch, *, start=None, deps=True):
    """start: the commit to begin from, instead of the main checkout's HEAD. deps=False is for code that nobody here has
    read: it installs nothing and runs no hooks, because both can run files of the new folder
    (a hook of the project often installs packages)."""
    if not isinstance(branch, str) or not branch:
        raise ValueError('Enter a branch name for the new worktree.')
    repo = info(folder)
    if repo is None:
        raise ValueError(f'{folder} is not in a git repository.')
    main = repo['main']
    checked = _git(main, 'check-ref-format', '--branch', branch)
    if checked.returncode or checked.stdout.rstrip('\n') != branch:
        raise ValueError(f'"{branch}" is not a valid branch name.')
    if branch.endswith(';'):
        raise ValueError(f'"{branch}" ends in ";", which tmux cannot store. Choose another branch name.')
    name = slug(branch)
    if not name:
        raise ValueError(f'"{branch}" needs a letter or a number for its folder name.')
    if _git(main, 'show-ref', '--verify', '--quiet', 'refs/heads/' + branch).returncode == 0:
        raise ValueError(f'Branch "{branch}" already exists.')
    base = Path(repo['base'])
    path = base / name
    if os.path.lexists(path):
        raise ValueError(f'{path} already exists.')
    if os.path.lexists(base) and not base.is_dir():
        raise ValueError(f'{base} is not a folder.')
    head = _git(main, 'rev-parse', '--verify', '--quiet', (start or 'HEAD') + '^{commit}')
    if head.returncode:
        raise ValueError('That commit is not in the repository.' if start else 'The repository has no commits yet.')
    base_fd, dir_fd, identity = _create_worktree_dir(base, name)
    try:
        try:
            # The project's own post-checkout hook runs in the new folder, and often installs packages there.
            hooks = () if deps else ('-c', 'core.hooksPath=/dev/null')
            added = _git(main, *hooks, 'worktree', 'add', '-b', branch, '--', str(path), head.stdout.strip(),
                         timeout=ADD_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f'Worktree creation timed out at {path}. Check it before retrying.') from exc
        if added.returncode:
            lines = added.stderr.strip().splitlines()
            raise RuntimeError('Could not create the worktree: ' + (lines[-1] if lines else 'git failed.'))
        if base_fd is not None and dir_fd is not None and identity is not None:
            if not _same_worktree_dir(base_fd, name, dir_fd, identity):
                try:
                    os.close(dir_fd)
                except OSError:
                    pass
                dir_fd, identity = None, None
    except BaseException:
        if dir_fd is not None:
            try:
                os.close(dir_fd)
            except OSError:
                pass
        raise
    finally:
        if base_fd is not None:
            try:
                os.close(base_fd)
            except OSError:
                pass
    try:
        deps = worktree_deps.install(path) if deps else None
    except Exception as exc:
        deps = worktree_deps.failed(exc)
    return Worktree({'branch': branch, 'path': str(path), 'deps': deps},
                    dir_fd=dir_fd, identity=identity, main=main)


def from_body(body, folder):
    return create(folder, body['worktree']) if 'worktree' in body else None


@contextmanager
def keeping(made):
    try:
        yield
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        if made is None:
            raise
        raise RuntimeError(f'The worktree is ready at {made["path"]} on branch {made["branch"]}, '
                           f'but the agent did not start: {exc}') from exc
    finally:
        if isinstance(made, Worktree):
            made.close()

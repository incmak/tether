"""Link dependencies for a new worktree from the server user's caches."""
import logging
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time

LOG = logging.getLogger(__name__)
INSTALL_TIMEOUT = 90
TOTAL_TIMEOUT = 180
LOCKFILES = {'pnpm-lock.yaml', 'pnpm-workspace.yaml', 'package-lock.json', 'uv.lock'}
COMMANDS = {'pnpm': ('install', '--frozen-lockfile'), 'uv': ('sync', '--frozen')}
STORES = {'pnpm': ('store', 'path'), 'uv': ('cache', 'dir')}
COLD_MESSAGES = {
    'pnpm': ('err_pnpm_no_offline_',),
    'uv': ('not found in the cache', 'not available in the cache', 'network connectivity is disabled',
           'networking is disabled', 'offline mode'),
}


def _run(args, folder, deadline, env, *, merge_stderr=False):
    if time.monotonic() >= deadline:
        raise subprocess.TimeoutExpired(args, 0)
    stderr = subprocess.STDOUT if merge_stderr else subprocess.PIPE
    with subprocess.Popen(args, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=stderr,
                          start_new_session=True) as process:
        try:
            output, errors = process.communicate(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
    return subprocess.CompletedProcess(args, process.returncode, output, errors)


def _result(folder, manager, status, detail, start, output=b'', extra=''):
    lines = output.decode(errors='replace').strip().splitlines()[-20:]
    return {'dir': str(folder), 'manager': manager, 'status': status,
            'seconds': time.monotonic() - start,
            'detail': '\n'.join(part for part in (detail, extra, *lines) if part)}


def _targets(tracked):
    folders = {}
    for name in tracked.split(b'\0'):
        path = Path(os.fsdecode(name))
        if path.name in LOCKFILES and len(path.parts) <= 4:
            folders.setdefault(path.parent, set()).add(path.name)

    workspaces = {folder for folder, files in folders.items()
                  if {'pnpm-lock.yaml', 'pnpm-workspace.yaml'} <= files}
    for folder, files in folders.items():
        # Treat descendant JS lockfiles as part of the enclosing pnpm workspace.
        if not workspaces.intersection(folder.parents):
            if 'pnpm-lock.yaml' in files:
                extra = 'package-lock.json also tracked; used pnpm.' if 'package-lock.json' in files else ''
                yield folder, 'pnpm', extra
            elif 'package-lock.json' in files:
                yield folder, 'npm', ''
        if 'uv.lock' in files:
            yield folder, 'uv', ''


def _existing_store(path):
    for candidate in (path, *path.parents):
        try:
            return candidate, os.stat(candidate)
        except FileNotFoundError:
            continue
    raise FileNotFoundError(path)


def _mount_id(path):
    # Linux rejects hardlinks across bind mounts even when st_dev matches.
    if not hasattr(os, 'O_PATH'):
        return None
    fd = os.open(path, os.O_PATH)
    try:
        with open(f'/proc/self/fdinfo/{fd}') as info:
            return next((line.strip() for line in info if line.startswith('mnt_id:')), None)
    except FileNotFoundError:
        return None
    finally:
        os.close(fd)


def _store_issue(store, folder, manager):
    parent, info = _existing_store(store)
    # pnpm can choose a mount-local store when it cannot link into the shared store.
    if (info.st_dev != os.stat(folder).st_dev or _mount_id(parent) != _mount_id(folder)
            or (manager == 'pnpm' and '.pnpm-store' in store.parts)):
        return 'store on another filesystem; hardlinks impossible'
    if info.st_uid != os.geteuid():
        return 'store is not owned by the server user'
    return ''


def _install(worktree, directory, manager, extra, deadline):
    start = time.monotonic()
    if manager == 'npm':
        return _result(directory, manager, 'npm',
                       'migration candidate: npm copies packages per worktree; move to pnpm', start)
    binary = shutil.which(manager)
    if not binary:
        return _result(directory, manager, 'skipped', f'{manager} is not on PATH', start, extra=extra)

    folder = worktree / directory
    env = dict(os.environ, NO_COLOR='1')
    if manager == 'uv':
        env['UV_LINK_MODE'] = 'hardlink'
    else:
        # pnpm 12 uses its own prefix. Earlier versions use npm_config_.
        for prefix in ('pnpm_config_', 'npm_config_'):
            env[prefix + 'package_import_method'] = 'hardlink'
            env[prefix + 'offline'] = 'true'  # The store probe can also bootstrap a pinned pnpm.
    try:
        probe = _run([binary, *STORES[manager]], folder, deadline, env)
        if probe.returncode:
            return _result(directory, manager, 'failed', f'Could not find the {manager} store',
                           start, probe.stderr or probe.stdout, extra)
        store = Path(os.fsdecode(probe.stdout.rstrip(b'\r\n')))
        if not store.is_absolute():
            return _result(directory, manager, 'failed', f'{manager} did not report an absolute store path',
                           start, probe.stdout, extra)
        issue = _store_issue(store, folder, manager)
        if issue:
            return _result(directory, manager, 'skipped', issue, start, extra=extra)
        command = [binary, *COMMANDS[manager], '--offline']
        run = _run(command, folder, min(deadline, time.monotonic() + INSTALL_TIMEOUT), env, merge_stderr=True)
    except subprocess.TimeoutExpired as exc:
        return _result(directory, manager, 'timeout', f'{manager} dependency setup timed out',
                       start, exc.output or exc.stderr or b'', extra)
    except OSError as exc:
        return _result(directory, manager, 'failed', f'{manager} dependency setup failed: {exc}',
                       start, extra=extra)

    output = run.stdout
    if run.returncode == 0:
        return _result(directory, manager, 'linked', '', start, output, extra)
    diagnostic = output.decode(errors='replace').lower()
    if any(message in diagnostic for message in COLD_MESSAGES[manager]):
        retry = ' '.join((manager, *COMMANDS[manager]))
        return _result(directory, manager, 'cold', f'Store is cold. Run `{retry}`.', start, output, extra)
    return _result(directory, manager, 'failed', f'{manager} exited with status {run.returncode}',
                   start, output, extra)


def install(worktree):
    """Return one result per dependency install or migration candidate."""
    start = time.monotonic()
    if os.environ.get('TETHER_WORKTREE_DEPS') == '0':
        return [_result('.', 'pnpm', 'disabled', 'TETHER_WORKTREE_DEPS=0', start)]

    env = dict(os.environ, GIT_TERMINAL_PROMPT='0', LC_ALL='C')
    for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE'):
        env.pop(key, None)
    deadline = start + TOTAL_TIMEOUT
    try:
        tracked = _run(['git', 'ls-files', '-z'], worktree, deadline, env)
        if tracked.returncode:
            return [_result('.', 'pnpm', 'failed', 'Could not list tracked lockfiles', start, tracked.stderr)]
        return [_install(worktree, directory, manager, extra, deadline)
                for directory, manager, extra in _targets(tracked.stdout)]
    except subprocess.TimeoutExpired as exc:
        return [_result('.', 'pnpm', 'timeout', 'Lockfile discovery timed out', start, exc.output or b'')]


def failed(exc):
    """Report an unexpected setup failure without affecting the new worktree."""
    LOG.warning('Worktree dependency setup failed', exc_info=exc)
    return [_result('.', 'pnpm', 'failed', 'Could not set up worktree dependencies', time.monotonic())]

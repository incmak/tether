"""Execute only the read operations available to Friday Ask's Bash tool."""
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

SERVER = Path(__file__).resolve().parent
# Isolated Python ignores caller-supplied Python paths. Import only from this installation.
if __name__ == '__main__':
    sys.path.insert(0, str(SERVER))

import paths
import worktree_release


# Claude matches the prefix. This program also checks the subcommand and options
# before passing argv to a program without a shell.
PREFIXES = (
    ('agent_backlog_cli.py', 'list'), ('agent_backlog_cli.py', 'show'),
    ('agent_tab_cli.py', 'list'), ('agent_tab_cli.py', 'name'),
    ('agent_reminder_cli.py', 'list'), ('agent_audit_cli.py', 'list'),
    ('worktree_release_cli.py', 'show'),
    ('git', 'log'), ('git', 'status'), ('git', 'show'), ('git', 'diff'),
    ('git', '-C', '*', 'log'), ('git', '-C', '*', 'status'),
    ('git', '-C', '*', 'show'), ('git', '-C', '*', 'diff'),
    ('tmux', 'list-panes'), ('tmux', 'list-windows'), ('tmux', 'list-sessions'),
    ('tmux', 'display-message', '-p'), ('tmux', 'capture-pane', '-p'),
    ('ps',), ('systemctl', '--user', 'status'), ('systemctl', 'status'), ('journalctl',),
)


# The tether tools listing uses sys.executable and the installed server path.
LAUNCH = shlex.join((sys.executable, '-I', '-B', str(SERVER / Path(__file__).name)))


class Refused(ValueError):
    pass


def _options(args, *, flags=(), values=(), positional=False):
    """Validate options as tokens so a flag value cannot become another option."""
    remaining = iter(args)
    for arg in remaining:
        key, eq, value = arg.partition('=')
        if arg in flags:
            continue
        if key in values:
            value = value if eq else next(remaining, '')
            if value and (not value.startswith('-') or re.fullmatch(r'-[0-9]+', value)):
                continue
        elif positional and not arg.startswith('-'):
            continue
        raise Refused()


def _git(args, run):
    folder = '.'
    if args[0] == '-C' and len(args) >= 3:
        folder, args = args[1], args[2:]
    action, *options = args
    if action == 'status':
        _options(options, flags=('-s', '-b', '--short', '--branch', '--porcelain', '--porcelain=v1',
                                 '--porcelain=v2', '--untracked-files=no', '--untracked-files=all'))
    elif action in ('log', 'show', 'diff'):
        before, sep, after = options, (), ()
        # Git treats arguments after -- as paths. Only the preceding arguments can be options.
        if '--' in options:
            boundary = options.index('--')
            before, sep, after = options[:boundary], ('--',), options[boundary + 1:]
        before = ['--max-count=' + arg[1:] if re.fullmatch(r'-[0-9]+', arg) else arg for arg in before]
        _options(before, flags=('--oneline', '--stat', '--name-only', '--name-status', '--patch', '-p', '--all',
                                '--no-merges', '--pretty', '--cached', '--staged', '--numstat', '--shortstat',
                                '--graph', '--decorate', '--no-decorate', '--first-parent', '--no-patch'),
                 values=('-n', '--max-count', '--format', '--since', '--until', '--grep', '--date'),
                 positional=True)
        options = [*before, *sep, *after]
    else:
        raise Refused()

    # Git diff turns into diff --no-index outside a work tree or when a path points outside it, and then
    # prints any file. So every path must stay inside the repository, and the folder must be a work tree.
    for arg in options:
        if arg.startswith('-'):
            continue
        for part in arg.split(':'):
            if part.startswith(('/', '~')) or '..' in part.split('/'):
                raise Refused()
    env = worktree_release._env()
    command = worktree_release.read_git_command(folder)
    inside = run([*command, 'rev-parse', '--is-inside-work-tree'], capture_output=True, env=env,
                 stdin=subprocess.DEVNULL, timeout=5)
    if inside.returncode != 0 or inside.stdout.strip() != b'true':
        raise Refused()
    filters = ()
    if action in ('status', 'diff'):
        result = run([*command, 'config', '-z', '--name-only', '--get-regexp', r'^filter\..*\.(clean|process)$'],
                     capture_output=True, env=env, timeout=5)
        if result.returncode not in (0, 1):
            return result.returncode
        filters = {os.fsdecode(key).split('.', 1)[1].rsplit('.', 1)[0]
                   for key in result.stdout.split(b'\0') if key}
    command = [*worktree_release.read_git_command(folder, sorted(filters)),
               '-c', 'submodule.recurse=false', '-c', 'diff.submodule=short', '-c', 'log.showSignature=false',
               '-c', f'gpg.openpgp.program={os.devnull}', '-c', f'gpg.ssh.program={os.devnull}',
               '-c', f'gpg.x509.program={os.devnull}', action]
    if action != 'status':
        command.extend(('--no-ext-diff', '--no-textconv'))
    if action in ('status', 'diff'):
        command.append('--ignore-submodules=all')
    return run([*command, *options], env=env, stdin=subprocess.DEVNULL, timeout=15).returncode


def _system_command(tool, args):
    if tool == 'tmux':
        action, *options = args
        if any(';' in arg or '#(' in arg for arg in options):
            raise Refused()
        # Only simple format variables. In particular, tmux formats can run shell commands.
        if action in ('list-panes', 'list-windows', 'list-sessions', 'display-message'):
            for index, arg in enumerate(options):
                if arg == '-F':
                    if index + 1 == len(options) or '#' in re.sub(r'#\{[\w@.-]+\}', '', options[index + 1]):
                        raise Refused()
                elif arg.startswith('-F='):
                    raise Refused()
        if action == 'list-panes':
            _options(options, flags=('-a', '-s'), values=('-F', '-t'))
        elif action == 'list-windows':
            _options(options, flags=('-a',), values=('-F', '-t'))
        elif action == 'list-sessions':
            _options(options, values=('-F',))
        elif action == 'display-message' and options[:1] == ['-p']:
            _options(options[1:], values=('-F', '-t'))
        elif action == 'capture-pane' and options[:1] == ['-p']:
            _options(options[1:], flags=('-J', '-q'), values=('-t', '-S', '-E'))
        else:
            raise Refused()
        return [paths.TMUX, action, *options]
    if tool == 'ps':
        _options(args, flags=('aux', '-ef', '-e', '-a', '-x', '-A', '-f'), values=('-o', '-p', '-u', '-U'))
        return [tool, *args]
    if tool == 'systemctl':
        *scope, action = args[:2] if args[:1] == ['--user'] else args[:1]
        units = args[len(scope) + 1:]
        if action != 'status' or any(not re.fullmatch(r'[\w.@:*?\\-]+', unit) or unit.startswith('-') for unit in units):
            raise Refused()
        return [tool, '--no-pager', '--no-ask-password', *scope, 'status', '--', *units]
    _options(args, flags=('--user', '--system', '-b', '--utc', '-r', '-q', '-k'),
             values=('-u', '--unit', '--user-unit', '-n', '--lines', '-o', '--output', '--since', '--until',
                     '-p', '--priority', '-g', '--grep'), positional=True)
    return [tool, '--no-pager', *args]


def execute(argv, run=subprocess.run):
    if not any(len(argv) >= len(prefix) and all(word == expected or expected == '*' for word, expected
                                               in zip(argv, prefix)) for prefix in PREFIXES):
        raise Refused()
    tool, *args = argv
    if tool == 'git':
        return _git(args, run)
    if tool.endswith('.py'):
        command = [sys.executable, '-E', '-B', str(SERVER / tool), *args]
    else:
        command = _system_command(tool, args)
    return run(command, stdin=subprocess.DEVNULL, timeout=15).returncode


def usage():
    return ('Allowed read commands (put them after this program; replace * with the repository folder):\n'
            + ''.join(f"  {' '.join(prefix)}\n" for prefix in PREFIXES))


def main():
    if sys.argv[1:] in (['--help'], ['-h']):
        print(usage(), end='')
        return 0
    try:
        return execute(sys.argv[1:])
    except Refused:
        print('Friday Ask allows only read commands and read options.', file=sys.stderr)
    except (OSError, subprocess.SubprocessError):
        print('Friday Ask could not read the requested information.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())

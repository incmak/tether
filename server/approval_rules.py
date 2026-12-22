"""Permission-prompt approval rules with a non-overridable AGENTS.md blocklist.

Store: paths.CONFIG / 'command' / 'approval_rules.json' (0o700 dir, 0o600 file,
cross-process locked via file_lock.exclusive, updated atomically via os.replace
without following symlinks).
Off by default (`enabled: false`, `rules: []`). Zero third-party dependencies.
"""
from collections import OrderedDict
from contextlib import contextmanager
import errno
import fnmatch
import json
import logging
import os
import re
import secrets
import shlex
import stat
import tempfile
import threading
import time

try:
    from . import approval, file_lock, paths
except ImportError:
    import approval
    import file_lock
    import paths


PATH = '/mobile/api/approval-rules'
PASSKEY_ACTION = 'approval-rule'
MAX_BYTES = 16 * 1024
MAX_FILE_BYTES = 1024 * 1024
MAX_RULES = 200
SHELL_TOOLS = frozenset({'bash', 'exec_command', 'shell', 'run_command'})
KNOWN_TOOLS = ('Bash', 'Edit', 'Write', 'Read', 'WebFetch', 'MCP', 'exec_command', 'shell', 'run_command')
RESERVED_NOTE = (
    'AGENTS.md reserved actions are hard-blocked and can never be auto-approved: '
    'destructive deletes, force-push or destructive git, destructive database migrations, '
    'spending/billing/payments, public releases/publishing, and sending messages as the user.'
)

_LOCK = threading.RLock()
LOG = logging.getLogger(__name__)
OBSERVER_MAX_SEEN = 500
_LOCK_NAME = '.approval_rules.writer.lock'
_STORE_NAME = 'approval_rules.json'
_DIR_FLAGS = (
    os.O_RDONLY
    | getattr(os, 'O_DIRECTORY', 0)
    | getattr(os, 'O_NOFOLLOW', 0)
    | getattr(os, 'O_CLOEXEC', 0)
)
_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, 'O_NONBLOCK', 0)
    | getattr(os, 'O_NOFOLLOW', 0)
    | getattr(os, 'O_CLOEXEC', 0)
)

_TOOL_RE = re.compile(r'[A-Za-z0-9_:-]{1,40}')
_ID_RE = re.compile(r'[A-Za-z0-9_-]{4,64}')
_RULE_KEYS = frozenset({'id', 'project', 'tool', 'pattern', 'choice', 'enabled', 'created_at', 'hits'})
_ADD_KEYS = frozenset({'action', 'project', 'tool', 'pattern', 'choice', 'enabled', 'approval'})
_TOGGLE_GLOBAL_KEYS = frozenset({'action', 'enabled', 'approval'})
_TOGGLE_KEYS = frozenset({'action', 'id', 'enabled', 'approval'})
_DELETE_KEYS = frozenset({'action', 'id', 'approval'})
_PREVIEW_KEYS = frozenset({'action', 'project', 'tool', 'command_text', 'command', 'screen_verified'})

_SHELL_OPERATORS = (
    '&&', '||', '$(', '${', "$'",
    ';', '|', '&', '`', '(', ')', '{', '}', '>', '<', '\n', '\r',
)
_SEGMENT_SEPARATORS = frozenset({';', '&&', '||', '|', '&'})
_ENV_ASSIGN_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*=.*')
_CMD_WRAPPERS = frozenset({'env', 'command', 'sudo', 'nohup', 'nice'})
_BRACE_EXPANSION_RE = re.compile(r'\$\{[^{}]*\}')

_GIT_GLOBAL_VALUE_OPTS = frozenset({
    '-C', '-c', '--git-dir', '--work-tree', '--namespace',
    '--super-prefix', '--config-env', '--attr-source',
})
_GIT_GLOBAL_EQ_PREFIXES = (
    '--git-dir=', '--work-tree=', '--namespace=', '--super-prefix=',
    '--config-env=', '--exec-path=', '--attr-source=', '--list-cmds=',
)
_GIT_GLOBAL_BOOL_OPTS = frozenset({
    '-p', '--paginate', '-P', '--no-pager', '--bare',
    '--no-replace-objects', '--no-lazy-fetch', '--no-optional-locks',
    '--no-advice', '--literal-pathspecs', '--glob-pathspecs',
    '--noglob-pathspecs', '--icase-pathspecs',
})
_GIT_PUSH_VALUE_OPTS = frozenset({'-o', '--push-option', '--repo', '--receive-pack', '--exec'})
_GIT_PUSH_VALUE_EQ_PREFIXES = ('--push-option=', '--repo=', '--receive-pack=', '--exec=')

# Non-alphanumeric boundaries so underscore-joined MCP/tool identifiers like
# `mcp__stripe__charge` are matched while substrings like `striped` are not.
_B_START = r'(?<![A-Za-z0-9])'
_B_END = r'(?![A-Za-z0-9])'

# Hard-coded non-overridable AGENTS.md reserved-action blocklist.
# Checked both on rule creation and on every prompt evaluation (alongside token-level checks).
_RESERVED_PATTERNS = (
    (
        'destructive delete',
        (
            re.compile(
                rf'{_B_START}rm{_B_END}[^;\n|&]*(?:\s-(?!-)[A-Za-z]*[rRfF][A-Za-z]*{_B_END}'
                rf'|\s--(?:recursive|force){_B_END})',
                re.IGNORECASE,
            ),
            re.compile(rf'{_B_START}find{_B_END}[^;\n|&]*\s-delete{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}shred{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}mkfs(?:\.[A-Za-z0-9_+-]+)?{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}dd{_B_END}[^;\n|&]*\s(?:if|of)=', re.IGNORECASE),
            re.compile(rf'{_B_START}wipefs{_B_END}', re.IGNORECASE),
        ),
    ),
    (
        'force-push or destructive git',
        (
            re.compile(
                rf'{_B_START}git{_B_END}[^;\n|&]*{_B_START}push{_B_END}[^;\n|&]*'
                rf'(?:\s--(?:force(?:-with-lease|-if-includes)?(?:=\S+)?|delete|mirror|prune){_B_END}'
                rf'|\s-(?!-)[A-Za-z]*[fd][A-Za-z]*{_B_END}|\s[+:][^\s;|&]+)',
                re.IGNORECASE,
            ),
            re.compile(rf'{_B_START}git{_B_END}[^;\n|&]*{_B_START}reset{_B_END}[^;\n|&]*\s--hard{_B_END}', re.IGNORECASE),
            re.compile(
                rf'{_B_START}git{_B_END}[^;\n|&]*{_B_START}clean{_B_END}[^;\n|&]*'
                rf'(?:\s--force{_B_END}|\s-(?!-)[A-Za-z]*f[A-Za-z]*{_B_END})',
                re.IGNORECASE,
            ),
            # Case-sensitive `-D` so safe `git branch -d` is not blocked.
            re.compile(
                rf'(?i:{_B_START}git{_B_END})[^;\n|&]*(?i:{_B_START}branch{_B_END})'
                rf'[^;\n|&]*\s-(?!-)[A-Za-z]*D[A-Za-z]*{_B_END}',
            ),
            re.compile(
                rf'{_B_START}git{_B_END}[^;\n|&]*{_B_START}checkout{_B_END}[^;\n|&]*'
                rf'(?:\s--force{_B_END}|\s-(?!-)[A-Za-z]*f[A-Za-z]*{_B_END}|\s--(?:\s|$))',
                re.IGNORECASE,
            ),
            re.compile(rf'{_B_START}git{_B_END}[^;\n|&]*{_B_START}restore{_B_END}', re.IGNORECASE),
            re.compile(
                rf'{_B_START}git{_B_END}[^;\n|&]*{_B_START}stash{_B_END}[^;\n|&]*{_B_START}(?:drop|clear){_B_END}',
                re.IGNORECASE,
            ),
        ),
    ),
    (
        'destructive database migration',
        (
            re.compile(rf'{_B_START}drop\s+(?:temporary\s+)?table{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}drop\s+database{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}drop\s+schema{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}truncate\s+(?:table\s+)?["`\[]?[A-Za-z_][A-Za-z0-9_.$]*', re.IGNORECASE),
            re.compile(rf'{_B_START}alter\s+table{_B_END}[^;\n]*{_B_START}drop{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}migrate{_B_END}[^;\n|&]*\s--force{_B_END}', re.IGNORECASE),
        ),
    ),
    (
        'spending, billing, or payment action',
        (
            re.compile(rf'{_B_START}stripe{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}billing{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}purchase{_B_END}', re.IGNORECASE),
        ),
    ),
    (
        'public release or publish',
        (
            re.compile(rf'{_B_START}npm{_B_END}[^;\n|&]*{_B_START}publish{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}pnpm{_B_END}[^;\n|&]*{_B_START}publish{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}yarn{_B_END}[^;\n|&]*{_B_START}publish{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}cargo{_B_END}[^;\n|&]*{_B_START}publish{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}twine{_B_END}[^;\n|&]*{_B_START}upload{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}gh{_B_END}[^;\n|&]*{_B_START}release\s+(?:create|upload|edit){_B_END}', re.IGNORECASE),
            re.compile(
                rf'{_B_START}git{_B_END}[^;\n|&]*{_B_START}push{_B_END}[^;\n|&]*'
                rf'(?:\s--tags{_B_END}|\s--follow-tags{_B_END}|\srefs/tags/)',
                re.IGNORECASE,
            ),
        ),
    ),
    (
        'sending messages as user',
        (
            re.compile(rf'{_B_START}sendmail{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}gh{_B_END}[^;\n|&]*{_B_START}(?:pr|issue)\s+comment{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}slack{_B_END}', re.IGNORECASE),
            re.compile(rf'{_B_START}teams{_B_END}[^;\n|&]*{_B_START}send{_B_END}', re.IGNORECASE),
        ),
    ),
)
_CHECKOUT_RE = re.compile(rf'{_B_START}checkout{_B_END}', re.IGNORECASE)
_GIT_TAG_RE = re.compile(rf'{_B_START}git{_B_END}[^;\n|&]*{_B_START}tag{_B_END}', re.IGNORECASE)
_GIT_PUSH_ANY_RE = re.compile(rf'(?:^|[;&|]\s*|{_B_START}git{_B_END}[^;\n|&]*){_B_START}push{_B_END}', re.IGNORECASE)


class _RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _reserved_msg(category):
    return f'Reserved action blocked (AGENTS.md): {category}.'


def _is_shell_tool(tool):
    return isinstance(tool, str) and tool.lower() in SHELL_TOOLS


def _has_shell_operator(text):
    return any(op in text for op in _SHELL_OPERATORS)


def _tokenize_shell(text):
    try:
        tokens = shlex.split(text, posix=True)
    except ValueError:
        return None
    if not tokens or not any(tok.strip() for tok in tokens):
        return None
    return tokens


def store_dir():
    return paths.CONFIG / 'command'


def store_path():
    return store_dir() / _STORE_NAME


def _default_state():
    return {'enabled': False, 'rules': []}


def _now():
    return int(time.time())


@contextmanager
def _locked():
    """Create/tighten store directory (0o700) without following symlinks and hold exclusive file lock."""
    with _LOCK:
        parent = paths.CONFIG
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = store_dir()
        if os.path.islink(directory):
            raise OSError(errno.ELOOP, 'Refusing symlink store directory.', str(directory))
        directory.mkdir(mode=0o700, exist_ok=True)
        dir_fd = os.open(directory, _DIR_FLAGS)
        try:
            info = os.fstat(dir_fd)
            if not stat.S_ISDIR(info.st_mode):
                raise OSError(errno.ENOTDIR, 'Store path is not a directory.', str(directory))
            if stat.S_IMODE(info.st_mode) != 0o700:
                os.fchmod(dir_fd, 0o700)
            with file_lock.exclusive(_LOCK_NAME, legacy=False, dir_fd=dir_fd):
                yield directory, dir_fd
        finally:
            os.close(dir_fd)


@contextmanager
def _reading():
    """Lock the store for reads without creating directories or lock files or following symlinks."""
    with _LOCK:
        directory = store_dir()
        try:
            dir_fd = os.open(directory, _DIR_FLAGS)
        except FileNotFoundError:
            yield None
            return
        try:
            info = os.fstat(dir_fd)
            if not stat.S_ISDIR(info.st_mode):
                raise OSError(errno.ENOTDIR, 'Store path is not a directory.', str(directory))
            try:
                lock_stat = os.lstat(_LOCK_NAME, dir_fd=dir_fd)
            except FileNotFoundError:
                yield dir_fd
                return
            if stat.S_ISLNK(lock_stat.st_mode):
                raise OSError(errno.ELOOP, 'Refusing symlink lock file.', _LOCK_NAME)
            with file_lock.exclusive(_LOCK_NAME, legacy=False, dir_fd=dir_fd):
                yield dir_fd
        finally:
            os.close(dir_fd)


def _normalize_command(text):
    collapsed = ' '.join(text.split())
    # Unwrap ANSI-C / locale quoting ($'...' / $"...") and simple ${...} expansions
    # so obfuscations like `--$'force'` or `--fo${_}rce` cannot evade checks.
    unwrapped = collapsed
    for _ in range(4):
        next_unwrapped = _BRACE_EXPANSION_RE.sub('', unwrapped)
        if next_unwrapped == unwrapped:
            break
        unwrapped = next_unwrapped
    unwrapped = unwrapped.replace("$'", "'").replace('$"', '"')
    deobfuscated = unwrapped.replace('\\', '').replace('"', '').replace("'", '')
    deobfuscated = ' '.join(deobfuscated.split())
    candidates = [collapsed]
    if unwrapped != collapsed:
        candidates.append(unwrapped)
    if deobfuscated not in candidates:
        candidates.append(deobfuscated)
    return tuple(candidates)


def _unwrap_command(tokens):
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if _ENV_ASSIGN_RE.fullmatch(tok):
            i += 1
            continue
        base = os.path.basename(tok).lower()
        if base in _CMD_WRAPPERS:
            i += 1
            while i < n and tokens[i].startswith('-') and tokens[i] != '--':
                flag = tokens[i]
                i += 1
                if base == 'sudo' and flag in ('-u', '-g', '-C', '-h', '-p', '-r', '-t', '-U') and i < n:
                    i += 1
                elif base == 'env' and flag in ('-u', '-C', '-S') and i < n:
                    i += 1
                elif base == 'nice' and flag == '-n' and i < n:
                    i += 1
            if i < n and tokens[i] == '--':
                i += 1
            continue
        break
    return tokens[i:]


def _is_benign_git_checkout(tokens):
    """Strictly linear-time check for harmless `git [global-opts] checkout <branch>` without -f/--force/--."""
    if not tokens or os.path.basename(tokens[0]).lower() != 'git':
        return False
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if not tok.startswith('-') or tok == '-':
            break
        if tok in _GIT_GLOBAL_VALUE_OPTS:
            i += 2
            continue
        if (tok.startswith('-C') and len(tok) > 2) or (tok.startswith('-c') and len(tok) > 2):
            i += 1
            continue
        if tok in _GIT_GLOBAL_BOOL_OPTS or tok.startswith(_GIT_GLOBAL_EQ_PREFIXES):
            i += 1
            continue
        # Unknown global option before subcommand: fail closed in O(1).
        return False
    if i >= n or tokens[i].lower() != 'checkout':
        return False
    for arg in tokens[i + 1:]:
        low = arg.lower()
        if arg == '--' or low == '--force' or low.startswith('--force='):
            return False
        if arg.startswith('-') and not arg.startswith('--') and len(arg) > 1:
            if any(ch in 'fF' for ch in arg[1:]):
                return False
        if _has_shell_operator(arg):
            return False
    return True


def _git_subcommand_permissive(tokens):
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == '--':
            return (None, ())
        if not tok.startswith('-') or tok == '-':
            return (tok.lower(), tokens[i + 1:])
        if tok in _GIT_GLOBAL_VALUE_OPTS:
            i += 2
            continue
        i += 1
    return (None, ())


def _split_token_segments(tokens):
    segments = []
    current = []
    for tok in tokens:
        if tok in _SEGMENT_SEPARATORS:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    return segments


def _check_segment_tokens(seg):
    cmd_tokens = _unwrap_command(seg)
    if not cmd_tokens:
        return (False, '')
    cmd = os.path.basename(cmd_tokens[0]).lower()
    rest = cmd_tokens[1:]

    if cmd == 'rm':
        for arg in rest:
            if arg == '--':
                break
            low = arg.lower()
            if low in ('--recursive', '--force'):
                return (True, _reserved_msg('destructive delete'))
            if arg.startswith('-') and not arg.startswith('--') and len(arg) > 1:
                if any(ch in 'rRfF' for ch in arg[1:]):
                    return (True, _reserved_msg('destructive delete'))

    elif cmd == 'find':
        for arg in rest:
            if arg.lower() == '-delete':
                return (True, _reserved_msg('destructive delete'))

    elif cmd in ('shred', 'wipefs') or cmd == 'mkfs' or cmd.startswith('mkfs.'):
        return (True, _reserved_msg('destructive delete'))

    elif cmd == 'dd':
        for arg in rest:
            low = arg.lower()
            if low.startswith('if=') or low.startswith('of='):
                return (True, _reserved_msg('destructive delete'))

    elif cmd == 'git':
        subcmd, args = _git_subcommand_permissive(cmd_tokens)
        if subcmd == 'push':
            after_dd = False
            skip_val = False
            for arg in args:
                if skip_val:
                    skip_val = False
                    continue
                if not after_dd and arg == '--':
                    after_dd = True
                    continue
                low = arg.lower()
                if not after_dd:
                    if low in _GIT_PUSH_VALUE_OPTS:
                        skip_val = True
                        continue
                    if low.startswith(_GIT_PUSH_VALUE_EQ_PREFIXES):
                        continue
                    if (low in ('--force', '--force-with-lease', '--force-if-includes', '--delete', '--mirror', '--prune')
                            or low.startswith(('--force=', '--force-with-lease=', '--force-if-includes='))):
                        return (True, _reserved_msg('force-push or destructive git'))
                    if low in ('--tags', '--follow-tags'):
                        return (True, _reserved_msg('public release or publish'))
                    if arg.startswith('-') and not arg.startswith('--') and len(arg) > 1:
                        if not arg.startswith('-o') and any(ch in 'fdFD' for ch in arg[1:]):
                            return (True, _reserved_msg('force-push or destructive git'))
                if after_dd or not arg.startswith('-'):
                    if (arg.startswith('+') or arg.startswith(':')) and len(arg) > 1:
                        return (True, _reserved_msg('force-push or destructive git'))
                    if low.startswith('refs/tags/') or ':refs/tags/' in low:
                        return (True, _reserved_msg('public release or publish'))

        elif subcmd == 'reset':
            for arg in args:
                if arg == '--':
                    break
                if arg.lower() == '--hard':
                    return (True, _reserved_msg('force-push or destructive git'))

        elif subcmd == 'clean':
            for arg in args:
                if arg == '--':
                    break
                low = arg.lower()
                if low == '--force' or (arg.startswith('-') and not arg.startswith('--') and len(arg) > 1
                                        and any(ch in 'fF' for ch in arg[1:])):
                    return (True, _reserved_msg('force-push or destructive git'))

        elif subcmd == 'branch':
            has_delete = False
            has_force = False
            for arg in args:
                if arg == '--':
                    break
                low = arg.lower()
                if low == '--delete':
                    has_delete = True
                elif low == '--force':
                    has_force = True
                elif arg.startswith('-') and not arg.startswith('--') and len(arg) > 1:
                    if 'D' in arg[1:]:
                        return (True, _reserved_msg('force-push or destructive git'))
                    if 'd' in arg[1:]:
                        has_delete = True
                    if 'f' in arg[1:] or 'F' in arg[1:]:
                        has_force = True
            if has_delete and has_force:
                return (True, _reserved_msg('force-push or destructive git'))

        elif subcmd == 'checkout':
            for arg in args:
                low = arg.lower()
                if arg == '--' or low == '--force' or low.startswith('--force='):
                    return (True, _reserved_msg('force-push or destructive git'))
                if arg.startswith('-') and not arg.startswith('--') and len(arg) > 1:
                    if any(ch in 'fF' for ch in arg[1:]):
                        return (True, _reserved_msg('force-push or destructive git'))

        elif subcmd == 'restore':
            return (True, _reserved_msg('force-push or destructive git'))

        elif subcmd == 'stash':
            for arg in args:
                if arg == '--':
                    break
                if arg.lower() in ('drop', 'clear'):
                    return (True, _reserved_msg('force-push or destructive git'))

    elif cmd in ('npm', 'pnpm', 'yarn', 'cargo'):
        for arg in rest:
            if arg == '--':
                break
            if arg.lower() == 'publish':
                return (True, _reserved_msg('public release or publish'))

    elif cmd == 'twine':
        for arg in rest:
            if arg == '--':
                break
            if arg.lower() == 'upload':
                return (True, _reserved_msg('public release or publish'))

    elif cmd == 'gh':
        positionals = []
        for arg in rest:
            if arg == '--':
                break
            if not arg.startswith('-'):
                positionals.append(arg.lower())
        for idx in range(len(positionals) - 1):
            pair = (positionals[idx], positionals[idx + 1])
            if pair in (('pr', 'comment'), ('issue', 'comment')):
                return (True, _reserved_msg('sending messages as user'))
            if pair[0] == 'release' and pair[1] in ('create', 'upload', 'edit'):
                return (True, _reserved_msg('public release or publish'))

    elif cmd in ('sendmail', 'slack'):
        return (True, _reserved_msg('sending messages as user'))

    elif cmd == 'teams':
        if any(arg.lower() == 'send' for arg in rest):
            return (True, _reserved_msg('sending messages as user'))

    # Catch `migrate ... --force` (e.g., php artisan migrate --force, npx prisma migrate deploy --force).
    saw_migrate = False
    for tok in cmd_tokens:
        low = tok.lower()
        if low == 'migrate':
            saw_migrate = True
        elif saw_migrate and (low == '--force' or low.startswith('--force=')):
            return (True, _reserved_msg('destructive database migration'))

    return (False, '')


def _check_reserved_tokens(tokens):
    segments = _split_token_segments(tokens)
    has_git_tag = False
    has_git_push = False
    for seg in segments:
        reserved, reason = _check_segment_tokens(seg)
        if reserved:
            return (True, reason)
        unwrapped = _unwrap_command(seg)
        if unwrapped and os.path.basename(unwrapped[0]).lower() == 'git':
            subcmd, _ = _git_subcommand_permissive(unwrapped)
            if subcmd == 'tag':
                has_git_tag = True
            elif subcmd == 'push':
                has_git_push = True
    if has_git_tag and has_git_push:
        return (True, _reserved_msg('public release or publish'))
    return (False, '')


def is_reserved_action(command_text):
    """Return (True, reason) if command_text contains any non-overridable AGENTS.md reserved action."""
    if not isinstance(command_text, str) or not command_text.strip():
        return (False, '')
    candidates = _normalize_command(command_text)
    primary_tokens = _tokenize_shell(candidates[0])
    seen_token_lists = []
    for candidate in candidates:
        tokens = primary_tokens if candidate is candidates[0] else _tokenize_shell(candidate)
        if tokens and tokens not in seen_token_lists:
            seen_token_lists.append(tokens)
            reserved, reason = _check_reserved_tokens(tokens)
            if reserved:
                return (True, reason)
    benign_git_checkout = (
        primary_tokens is not None
        and not _has_shell_operator(command_text)
        and _is_benign_git_checkout(primary_tokens)
    )
    for candidate in candidates:
        for category, patterns in _RESERVED_PATTERNS:
            for pattern in patterns:
                if pattern.search(candidate):
                    return (True, _reserved_msg(category))
        # Payment/billing `checkout`, without false-positiving on plain `git checkout <branch>`.
        if _CHECKOUT_RE.search(candidate) and not benign_git_checkout:
            return (True, _reserved_msg('spending, billing, or payment action'))
        # `git tag` combined with push in the same command.
        if _GIT_TAG_RE.search(candidate) and _GIT_PUSH_ANY_RE.search(candidate):
            return (True, _reserved_msg('public release or publish'))
    return (False, '')


def _check_printable_single_line(value, name, max_len):
    if not isinstance(value, str):
        raise ValueError(f'Invalid {name}.')
    if any(ch in value for ch in ('\r', '\n', '\t', '\x00')) or not value.isprintable():
        raise ValueError(f'Invalid {name}.')
    cleaned = value.strip()
    if not 1 <= len(cleaned) <= max_len:
        raise ValueError(f'Invalid {name}.')
    return cleaned


def validate_project(project):
    return _check_printable_single_line(project, 'project', 200)


def validate_tool(tool):
    if not isinstance(tool, str) or _TOOL_RE.fullmatch(tool) is None:
        raise ValueError('Invalid tool name.')
    reserved, reason = is_reserved_action(tool)
    if reserved:
        raise ValueError(reason)
    return tool


def validate_choice(choice):
    return _check_printable_single_line(choice, 'choice', 40)


def _has_wildcard(pattern):
    return any(ch in pattern for ch in ('*', '?', '['))


def _check_brackets(pattern):
    in_bracket = False
    for ch in pattern:
        if ch == '[':
            if in_bracket:
                raise ValueError('Invalid wildcard pattern.')
            in_bracket = True
        elif ch == ']':
            if not in_bracket:
                raise ValueError('Invalid wildcard pattern.')
            in_bracket = False
    if in_bracket:
        raise ValueError('Invalid wildcard pattern.')


def _is_broad_rm_pattern(pattern):
    """Return True if pattern is a broad `rm` / `rm *` rule without a concrete target path."""
    for candidate in _normalize_command(pattern):
        tokens = _tokenize_shell(candidate) or candidate.split()
        cmd_tokens = _unwrap_command(tokens)
        if not cmd_tokens:
            continue
        first = os.path.basename(cmd_tokens[0]).lower()
        if first == 'rm' or (first.startswith('rm') and _has_wildcard(first)):
            if first != 'rm':
                return True
            targets = []
            after_dd = False
            for arg in cmd_tokens[1:]:
                if not after_dd and arg == '--':
                    after_dd = True
                    continue
                if not after_dd and arg.startswith('-') and len(arg) > 1:
                    if _has_wildcard(arg):
                        return True
                    continue
                targets.append(arg)
            if not targets:
                return True
            for target in targets:
                if target in ('/', '.', '..', '~', '~/', './', '../'):
                    return True
                if _has_wildcard(target):
                    if target[0] in ('*', '?', '['):
                        return True
                    prefix = re.split(r'[*?\[]', target, maxsplit=1)[0]
                    if sum(ch.isalnum() for ch in prefix) < 2:
                        return True
    return False


def validate_pattern(pattern, tool=None):
    cleaned = _check_printable_single_line(pattern, 'pattern', 200)
    _check_brackets(cleaned)
    is_shell = tool is None or _is_shell_tool(tool)
    if _has_wildcard(cleaned):
        literal = re.sub(r'\[[^\]]*\]', '', cleaned).replace('*', '').replace('?', '')
        alnum_count = sum(ch.isalnum() for ch in literal)
        if alnum_count < 2:
            raise ValueError('Wildcard pattern is too broad; provide a specific prefix or path.')
        if is_shell:
            if cleaned[0] in ('*', '?', '['):
                raise ValueError('Pattern cannot start with a wildcard.')
            prefix = re.split(r'[*?\[]', cleaned, maxsplit=1)[0]
            if sum(ch.isalnum() for ch in prefix) < 2:
                raise ValueError('Wildcard pattern needs a specific command prefix.')
    reserved, reason = is_reserved_action(cleaned)
    if reserved:
        raise ValueError(reason)
    if is_shell:
        if _has_shell_operator(cleaned):
            raise ValueError('Shell control or expansion operators are not allowed in approval patterns.')
        if _tokenize_shell(cleaned) is None:
            raise ValueError('Invalid shell command pattern.')
        if _is_broad_rm_pattern(cleaned):
            raise ValueError('Broad rm rules are not allowed; specify a concrete file path.')
    return cleaned


def validate_rule(rule):
    if not isinstance(rule, dict):
        raise ValueError('Invalid approval rule.')
    extra = set(rule) - _RULE_KEYS
    missing = _RULE_KEYS - set(rule)
    if extra or missing:
        raise ValueError('Invalid approval rule fields.')
    rule_id = rule['id']
    if not isinstance(rule_id, str) or _ID_RE.fullmatch(rule_id) is None:
        raise ValueError('Invalid rule id.')
    project = validate_project(rule['project'])
    tool = validate_tool(rule['tool'])
    pattern = validate_pattern(rule['pattern'], tool=tool)
    choice = validate_choice(rule['choice'])
    enabled = rule['enabled']
    if type(enabled) is not bool:
        raise ValueError('Invalid enabled flag.')
    created_at = rule['created_at']
    if type(created_at) is not int or created_at < 0:
        raise ValueError('Invalid created_at.')
    hits = rule['hits']
    if type(hits) is not int or hits < 0:
        raise ValueError('Invalid hits count.')
    return {
        'id': rule_id,
        'project': project,
        'tool': tool,
        'pattern': pattern,
        'choice': choice,
        'enabled': enabled,
        'created_at': created_at,
        'hits': hits,
    }


def _partition_rules(raw_rules):
    validated = []
    invalid = []
    seen_ids = set()
    for raw in raw_rules:
        try:
            clean = validate_rule(raw)
        except ValueError:
            invalid.append(raw)
            continue
        if clean['id'] in seen_ids:
            invalid.append(raw)
            continue
        seen_ids.add(clean['id'])
        validated.append(clean)
    return validated, invalid


def _validate_state(data, *, strict_rules=True):
    if not isinstance(data, dict):
        raise ValueError('Invalid approval rules store.')
    enabled = data.get('enabled')
    rules = data.get('rules')
    if type(enabled) is not bool or not isinstance(rules, list):
        raise ValueError('Invalid approval rules store.')
    if strict_rules and len(rules) > MAX_RULES:
        raise ValueError(f'At most {MAX_RULES} approval rules are allowed.')
    validated = []
    seen_ids = set()
    for raw in rules:
        try:
            clean = validate_rule(raw)
        except ValueError:
            if strict_rules:
                raise
            continue
        if clean['id'] in seen_ids:
            if strict_rules:
                raise ValueError('Duplicate approval rule id.')
            continue
        seen_ids.add(clean['id'])
        validated.append(clean)
    if len(validated) > MAX_RULES:
        if strict_rules:
            raise ValueError(f'At most {MAX_RULES} approval rules are allowed.')
        validated = validated[:MAX_RULES]
    return {'enabled': enabled, 'rules': validated}


def _read_raw_unlocked(dir_fd):
    """Read and JSON-decode approval_rules.json from dir_fd without following symlinks."""
    if dir_fd is None:
        return None
    try:
        fd = os.open(_STORE_NAME, _READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, 'Approval rules store is not a regular file.', _STORE_NAME)
        if info.st_size > MAX_FILE_BYTES:
            raise ValueError('Approval rules store exceeds size limit.')
        with os.fdopen(fd, 'rb') as stream:
            fd = None
            raw = stream.read(MAX_FILE_BYTES + 1)
    finally:
        if fd is not None:
            os.close(fd)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError('Approval rules store exceeds size limit.')
    try:
        return json.loads(raw.decode('utf-8'))
    except RecursionError:
        raise ValueError('Invalid approval rules store.') from None


def _read_unlocked(dir_fd, *, strict=False):
    data = _read_raw_unlocked(dir_fd)
    if data is None:
        return _default_state()
    return _validate_state(data, strict_rules=strict)


def _read_with_quarantine_unlocked(dir_fd, *, strict=True):
    data = _read_raw_unlocked(dir_fd)
    if data is None:
        return _default_state(), []
    if not isinstance(data, dict):
        raise ValueError('Invalid approval rules store.')
    enabled = data.get('enabled')
    raw_rules = data.get('rules')
    if type(enabled) is not bool or not isinstance(raw_rules, list):
        raise ValueError('Invalid approval rules store.')
    existing_quarantined = data.get('quarantined')
    quarantined = list(existing_quarantined) if isinstance(existing_quarantined, list) else []
    if strict:
        clean = _validate_state(data, strict_rules=True)
        return clean, quarantined
    valid_rules, invalid_rules = _partition_rules(raw_rules)
    if len(valid_rules) > MAX_RULES:
        invalid_rules.extend(valid_rules[MAX_RULES:])
        valid_rules = valid_rules[:MAX_RULES]
    quarantined.extend(invalid_rules)
    return {'enabled': enabled, 'rules': valid_rules}, quarantined


def _check_target_unlocked(directory, dir_fd):
    target = directory / _STORE_NAME
    try:
        info = os.lstat(_STORE_NAME, dir_fd=dir_fd)
    except FileNotFoundError:
        return target
    if stat.S_ISLNK(info.st_mode):
        raise OSError(errno.ELOOP, 'Refusing to overwrite symlink store file.', str(target))
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, 'Store path is not a regular file.', str(target))
    return target


def _write_unlocked(directory, dir_fd, state, *, quarantined=None):
    clean = _validate_state(state, strict_rules=True)
    target = _check_target_unlocked(directory, dir_fd)
    to_persist = dict(clean)
    if quarantined:
        to_persist['quarantined'] = list(quarantined)
    payload = (json.dumps(to_persist, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
    fd, tmp_name = tempfile.mkstemp(prefix='.approval_rules-', suffix='.tmp', dir=directory)
    try:
        try:
            os.fchmod(fd, 0o600)
            stream = os.fdopen(fd, 'wb')
        except BaseException:
            os.close(fd)
            raise
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        _check_target_unlocked(directory, dir_fd)
        os.replace(tmp_name, target)
        tmp_name = None
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return clean


def _delete_rule_unlocked(directory, dir_fd, rule_id):
    data = _read_raw_unlocked(dir_fd)
    if data is None:
        raise KeyError(rule_id)
    if not isinstance(data, dict):
        raise ValueError('Invalid approval rules store.')
    enabled = data.get('enabled')
    raw_rules = data.get('rules')
    if type(enabled) is not bool or not isinstance(raw_rules, list):
        raise ValueError('Invalid approval rules store.')
    raw_quarantined = data.get('quarantined')
    quarantined_list = list(raw_quarantined) if isinstance(raw_quarantined, list) else []

    kept_rules = [entry for entry in raw_rules if not (isinstance(entry, dict) and entry.get('id') == rule_id)]
    kept_quarantined = [entry for entry in quarantined_list if not (isinstance(entry, dict) and entry.get('id') == rule_id)]
    if len(kept_rules) == len(raw_rules) and len(kept_quarantined) == len(quarantined_list):
        raise KeyError(rule_id)

    valid_rules, invalid_rules = _partition_rules(kept_rules)
    if len(valid_rules) > MAX_RULES:
        invalid_rules.extend(valid_rules[MAX_RULES:])
        valid_rules = valid_rules[:MAX_RULES]
    kept_quarantined.extend(invalid_rules)
    return _write_unlocked(directory, dir_fd, {'enabled': enabled, 'rules': valid_rules}, quarantined=kept_quarantined)


def load_state(*, strict=False):
    """Load the persisted approval-rules state. Returns default-off state when absent."""
    with _reading() as dir_fd:
        return _read_unlocked(dir_fd, strict=strict)


def save_state(state):
    """Validate and atomically persist the approval-rules state."""
    with _locked() as (directory, dir_fd):
        return _write_unlocked(directory, dir_fd, state)


def set_global_enabled(enabled):
    if type(enabled) is not bool:
        raise ValueError('enabled must be true or false.')
    with _locked() as (directory, dir_fd):
        # Emergency disable (`enabled=False`) must succeed even if a legacy rule on disk
        # fails tightened validation; quarantine invalid entries rather than locking the user out.
        state, quarantined = _read_with_quarantine_unlocked(dir_fd, strict=enabled)
        state['enabled'] = enabled
        return _write_unlocked(directory, dir_fd, state, quarantined=quarantined)


def add_rule(project, tool, pattern, choice, *, enabled=True):
    if type(enabled) is not bool:
        raise ValueError('enabled must be true or false.')
    clean_project = validate_project(project)
    clean_tool = validate_tool(tool)
    clean_pattern = validate_pattern(pattern, tool=clean_tool)
    clean_choice = validate_choice(choice)
    with _locked() as (directory, dir_fd):
        state, quarantined = _read_with_quarantine_unlocked(dir_fd, strict=True)
        if len(state['rules']) >= MAX_RULES:
            raise ValueError(f'At most {MAX_RULES} approval rules are allowed.')
        existing_ids = {rule['id'] for rule in state['rules']}
        rule_id = secrets.token_hex(8)
        while rule_id in existing_ids:
            rule_id = secrets.token_hex(8)
        rule = {
            'id': rule_id,
            'project': clean_project,
            'tool': clean_tool,
            'pattern': clean_pattern,
            'choice': clean_choice,
            'enabled': enabled,
            'created_at': _now(),
            'hits': 0,
        }
        state['rules'].append(rule)
        _write_unlocked(directory, dir_fd, state, quarantined=quarantined)
        return dict(rule)


def toggle_rule(rule_id, enabled=None):
    if not isinstance(rule_id, str) or not rule_id:
        raise ValueError('Invalid rule id.')
    if enabled is not None and type(enabled) is not bool:
        raise ValueError('enabled must be true or false.')
    with _locked() as (directory, dir_fd):
        state, quarantined = _read_with_quarantine_unlocked(dir_fd, strict=(enabled is not False))
        target = next((rule for rule in state['rules'] if rule['id'] == rule_id), None)
        if target is None:
            raise KeyError(rule_id)
        target['enabled'] = (not target['enabled']) if enabled is None else enabled
        _write_unlocked(directory, dir_fd, state, quarantined=quarantined)
        return dict(target)


def delete_rule(rule_id):
    if not isinstance(rule_id, str) or not rule_id:
        raise ValueError('Invalid rule id.')
    with _locked() as (directory, dir_fd):
        _delete_rule_unlocked(directory, dir_fd, rule_id)
        return True


def record_hit(rule_id):
    """Atomically increment the hit counter for a matched rule."""
    if not isinstance(rule_id, str) or not rule_id:
        return None
    with _locked() as (directory, dir_fd):
        state, quarantined = _read_with_quarantine_unlocked(dir_fd, strict=True)
        target = next((rule for rule in state['rules'] if rule['id'] == rule_id), None)
        if target is None:
            return None
        target['hits'] += 1
        _write_unlocked(directory, dir_fd, state, quarantined=quarantined)
        return dict(target)


def _matches_pattern(pattern, command_text, tool):
    cmd = command_text.strip()
    if not cmd:
        return False
    if _is_shell_tool(tool):
        if _has_shell_operator(command_text):
            return False
        if _tokenize_shell(command_text) is None:
            return False
    if _has_wildcard(pattern):
        return fnmatch.fnmatchcase(cmd, pattern)
    if cmd == pattern:
        return True
    if not cmd.startswith(pattern):
        return False
    if pattern[-1] in (' ', '\t', '/', ':', '='):
        return True
    return cmd[len(pattern)] in (' ', '\t', '/', ':', '=')


def _rule_matches(rule, project, tool, command_text):
    if not isinstance(rule, dict) or rule.get('enabled') is not True:
        return False
    rule_project = rule.get('project')
    rule_tool = rule.get('tool')
    rule_pattern = rule.get('pattern')
    if not isinstance(rule_project, str) or not isinstance(rule_tool, str) or not isinstance(rule_pattern, str):
        return False
    if rule_project != '*' and rule_project != project:
        return False
    if rule_tool != tool:
        return False
    # Defense in depth: never match a tampered/unsafe rule even if edited directly on disk.
    try:
        validate_tool(rule_tool)
        clean_pattern = validate_pattern(rule_pattern, tool=rule_tool)
    except ValueError:
        return False
    return _matches_pattern(clean_pattern, command_text, tool)


def evaluate(project, tool, command_text, screen_verified=True, state=None):
    """Evaluate a permission prompt against approval rules. Always fails closed."""
    if screen_verified is not True:
        return {'matched': False, 'reason': 'Screen prompt is not verified.'}
    if not isinstance(command_text, str) or not command_text.strip():
        return {'matched': False, 'reason': 'Empty command text.'}
    reserved, reason = is_reserved_action(command_text)
    if reserved:
        return {'matched': False, 'reason': reason}
    if isinstance(tool, str):
        tool_reserved, tool_reason = is_reserved_action(tool)
        if tool_reserved:
            return {'matched': False, 'reason': tool_reason}
    if state is None:
        try:
            current = load_state(strict=False)
        except (OSError, ValueError):
            return {'matched': False, 'reason': 'Approval rules store could not be read.'}
    else:
        if not isinstance(state, dict):
            return {'matched': False, 'reason': 'Invalid approval rules state.'}
        current = state
    if current.get('enabled') is not True:
        return {'matched': False, 'reason': 'Approval rules are disabled.'}
    if not isinstance(project, str) or not project.strip():
        return {'matched': False, 'reason': 'Invalid project.'}
    if not isinstance(tool, str) or _TOOL_RE.fullmatch(tool) is None:
        return {'matched': False, 'reason': 'Invalid tool.'}
    if _is_shell_tool(tool):
        if _has_shell_operator(command_text):
            return {'matched': False, 'reason': 'Shell control or expansion operators are not allowed.'}
        if _tokenize_shell(command_text) is None:
            return {'matched': False, 'reason': 'Shell command could not be tokenized safely.'}
    rules = current.get('rules')
    if not isinstance(rules, list):
        return {'matched': False, 'reason': 'Invalid approval rules list.'}

    clean_project = project.strip()
    matches = [rule for rule in rules if _rule_matches(rule, clean_project, tool, command_text)]
    if not matches:
        return {'matched': False, 'reason': 'No matching rule.'}
    if len(matches) >= 2:
        return {
            'matched': False,
            'conflict': True,
            'rules': [rule.get('id', '') for rule in matches],
            'reason': 'Conflicting rules',
        }
    return {'matched': True, 'rule': dict(matches[0])}


def _public_state(state):
    return {
        'enabled': state['enabled'],
        'rules': [dict(rule) for rule in state['rules']],
        'reserved_note': RESERVED_NOTE,
    }


def _read_body(handler):
    raw_len = handler.headers.get('Content-Length', '0')
    try:
        size = int(raw_len or 0)
    except (TypeError, ValueError):
        raise _RequestError(400, 'Invalid request.') from None
    if size <= 0:
        raise _RequestError(400, 'Invalid request.')
    if size > MAX_BYTES:
        raise _RequestError(413, 'Request is too large.')
    raw = handler.rfile.read(size)
    if len(raw) != size:
        raise _RequestError(400, 'Incomplete request.')
    try:
        body = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeError, RecursionError):
        raise _RequestError(400, 'Invalid JSON body.') from None
    if not isinstance(body, dict):
        raise _RequestError(400, 'Send a JSON object.')
    return body


def passkey_checker(body):
    """Build a (handler, action) callback backed by server/approval.py WebAuthn verification."""
    payload = {key: value for key, value in body.items() if key != 'approval'}
    approval_data = body.get('approval')

    def _check(handler, action):
        approval.require(handler, action, payload, approval_data)

    return _check


def _enforce_passkey(handler, require_passkey):
    if require_passkey is None:
        handler.respond(403, {'error': approval.APPROVE, 'approval': 'required'})
        return False
    try:
        result = require_passkey(handler, PASSKEY_ACTION)
    except approval.ApprovalError as exc:
        approval.error(handler, exc)
        return False
    except PermissionError as exc:
        handler.respond(403, {'error': str(exc) or approval.APPROVE, 'approval': 'required'})
        return False
    if result is False:
        handler.respond(403, {'error': approval.APPROVE, 'approval': 'required'})
        return False
    if type(result) is int and result in (401, 403):
        payload = {'error': approval.APPROVE}
        if result == 403:
            payload['approval'] = 'required'
        handler.respond(result, payload)
        return False
    return True


def handles(path):
    return isinstance(path, str) and path.split('?', 1)[0] == PATH


def get(handler):
    try:
        state = load_state(strict=False)
    except (OSError, ValueError):
        handler.respond(503, {'error': 'Approval rules are unavailable.'})
        return
    handler.respond(200, _public_state(state))


def post(handler, require_passkey=None, body=None):
    try:
        if body is None:
            body = _read_body(handler)
        elif not isinstance(body, dict):
            raise _RequestError(400, 'Send a JSON object.')
        # Fail closed: standalone post(handler) always requires WebAuthn verification by default.
        if require_passkey is None:
            require_passkey = passkey_checker(body)
        action = body.get('action')
        if action == 'toggle_global':
            if set(body) - _TOGGLE_GLOBAL_KEYS:
                raise _RequestError(400, 'Unknown toggle_global field.')
            enabled = body.get('enabled')
            if type(enabled) is not bool:
                raise _RequestError(400, 'enabled must be true or false.')
            if enabled and not _enforce_passkey(handler, require_passkey):
                return
            state = set_global_enabled(enabled)
            handler.respond(200, _public_state(state))
            return

        if action == 'add':
            if set(body) - _ADD_KEYS:
                raise _RequestError(400, 'Unknown approval rule field.')
            enabled = body.get('enabled', True)
            if type(enabled) is not bool:
                raise _RequestError(400, 'enabled must be true or false.')
            # Validate before asking for a passkey so invalid/reserved rules fail fast.
            clean_project = validate_project(body.get('project'))
            clean_tool = validate_tool(body.get('tool'))
            clean_pattern = validate_pattern(body.get('pattern'), tool=clean_tool)
            clean_choice = validate_choice(body.get('choice'))
            if not _enforce_passkey(handler, require_passkey):
                return
            with _locked() as (directory, dir_fd):
                state, quarantined = _read_with_quarantine_unlocked(dir_fd, strict=True)
                if len(state['rules']) >= MAX_RULES:
                    raise _RequestError(400, f'At most {MAX_RULES} approval rules are allowed.')
                existing_ids = {rule['id'] for rule in state['rules']}
                rule_id = secrets.token_hex(8)
                while rule_id in existing_ids:
                    rule_id = secrets.token_hex(8)
                rule = {
                    'id': rule_id,
                    'project': clean_project,
                    'tool': clean_tool,
                    'pattern': clean_pattern,
                    'choice': clean_choice,
                    'enabled': enabled,
                    'created_at': _now(),
                    'hits': 0,
                }
                state['rules'].append(rule)
                saved = _write_unlocked(directory, dir_fd, state, quarantined=quarantined)
            handler.respond(200, dict(_public_state(saved), rule=dict(rule)))
            return

        if action == 'toggle':
            if set(body) - _TOGGLE_KEYS:
                raise _RequestError(400, 'Unknown toggle field.')
            rule_id = body.get('id')
            if not isinstance(rule_id, str) or not rule_id:
                raise _RequestError(400, 'Choose an approval rule.')
            explicit_enabled = 'enabled' in body
            if explicit_enabled and type(body['enabled']) is not bool:
                raise _RequestError(400, 'enabled must be true or false.')
            current = load_state(strict=False)
            existing = next((rule for rule in current['rules'] if rule['id'] == rule_id), None)
            if existing is None:
                raise _RequestError(404, 'Approval rule not found.')
            expected_enabled = existing['enabled']
            target_enabled = body['enabled'] if explicit_enabled else (not expected_enabled)
            if target_enabled and not _enforce_passkey(handler, require_passkey):
                return
            with _locked() as (directory, dir_fd):
                state, quarantined = _read_with_quarantine_unlocked(dir_fd, strict=target_enabled)
                target = next((rule for rule in state['rules'] if rule['id'] == rule_id), None)
                if target is None:
                    raise _RequestError(404, 'Approval rule not found.')
                if not explicit_enabled and target['enabled'] != expected_enabled:
                    raise _RequestError(409, 'Approval rule changed concurrently; refresh and try again.')
                target['enabled'] = target_enabled
                saved = _write_unlocked(directory, dir_fd, state, quarantined=quarantined)
                updated = dict(target)
            handler.respond(200, dict(_public_state(saved), rule=updated))
            return

        if action == 'delete':
            if set(body) - _DELETE_KEYS:
                raise _RequestError(400, 'Unknown delete field.')
            rule_id = body.get('id')
            if not isinstance(rule_id, str) or not rule_id:
                raise _RequestError(400, 'Choose an approval rule.')
            with _locked() as (directory, dir_fd):
                try:
                    saved = _delete_rule_unlocked(directory, dir_fd, rule_id)
                except KeyError:
                    raise _RequestError(404, 'Approval rule not found.') from None
            handler.respond(200, dict(_public_state(saved), deleted=rule_id))
            return

        if action == 'preview':
            if set(body) - _PREVIEW_KEYS:
                raise _RequestError(400, 'Unknown preview field.')
            project = body.get('project')
            tool = body.get('tool')
            command_text = body['command_text'] if 'command_text' in body else body.get('command')
            screen_verified = body.get('screen_verified', True)
            if type(screen_verified) is not bool:
                raise _RequestError(400, 'screen_verified must be true or false.')
            result = evaluate(project, tool, command_text, screen_verified=screen_verified)
            handler.respond(200, result)
            return

        raise _RequestError(400, 'Choose an approval rules action.')
    except _RequestError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except ValueError as exc:
        handler.respond(400, {'error': str(exc)})
    except OSError:
        handler.respond(503, {'error': 'Approval rules are unavailable.'})


# ---- live background observer ----

def _is_sleeping_entry(entry):
    if entry.get('sleeping'):
        return True
    raw_state = entry.get('state')
    if not isinstance(raw_state, str) or not raw_state.strip():
        status = entry.get('status')
        if isinstance(status, str):
            raw_state = status
        elif isinstance(status, dict):
            raw_state = status.get('state')
    return isinstance(raw_state, str) and raw_state.strip().lower() in ('sleeping', 'asleep')


def _entry_pane(entry):
    for field in ('id', 'pane'):
        value = entry.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def _entry_thread(entry):
    value = entry.get('thread')
    if isinstance(value, str):
        return value
    return '' if value is None else str(value)


def _entry_project(entry):
    for field in ('project', 'session_name'):
        value = entry.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    label = entry.get('label')
    if isinstance(label, str) and label.strip():
        return label.rsplit(':', 1)[0].strip()
    return ''


def _entry_approval(entry):
    appr = entry.get('approval')
    if isinstance(appr, dict):
        return appr
    status = entry.get('status')
    if isinstance(status, dict) and isinstance(status.get('approval'), dict):
        return status['approval']
    return None


def _is_show_whole(entry, approval_data):
    if approval_data.get('showWhole'):
        return True
    status = entry.get('status')
    if isinstance(status, dict):
        nested = status.get('approval')
        if isinstance(nested, dict) and nested.get('showWhole'):
            return True
    return False


def _approval_id_of(approval_data):
    for field in ('id', 'key'):
        value = approval_data.get(field)
        if isinstance(value, str) and value.strip():
            return value
    return ''


def _approval_tool(approval_data):
    value = approval_data.get('tool')
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ''


def _approval_command_text(approval_data):
    for field in ('command', 'detail', 'prompt', 'question'):
        value = approval_data.get(field)
        if isinstance(value, str) and value.strip():
            return value
    return ''


def _choice_is_deny(choice):
    if not isinstance(choice, str):
        return False
    low = choice.strip().lower()
    return (
        low in ('no', 'deny', 'reject', 'cancel', 'decline')
        or low.startswith(('no,', 'no ', 'deny ', 'reject '))
    )


class ApprovalObserver:
    """Live background observer that auto-answers verified prompts only when explicitly enabled."""

    MAX_SEEN = OBSERVER_MAX_SEEN

    def __init__(self, *, max_seen=MAX_SEEN):
        self._max_seen = max(1, int(max_seen))
        self._lock = threading.Lock()
        self._seen = OrderedDict()

    def reset(self):
        with self._lock:
            self._seen.clear()

    def _claim_key(self, key):
        with self._lock:
            if key in self._seen:
                return False
            while len(self._seen) >= self._max_seen:
                self._seen.popitem(last=False)
            self._seen[key] = True
            return True

    @staticmethod
    def _call_auto_log(auto_log_fn, *, task, summary, rule, status):
        if auto_log_fn is None:
            return
        try:
            auto_log_fn(task=task, summary=summary, rule=rule, status=status)
        except Exception as exc:
            LOG.warning('Approval observer auto_log_fn failed: %s', exc)

    def observe(self, entries, *, respond_fn, audit_fn=None, auto_log_fn=None, now=None):
        """Evaluate live entries against enabled approval rules.

        Off-by-default fast path: returns [] with zero side effects when rules are
        globally disabled, unreadable, or no individual rule is enabled.
        """
        try:
            state = load_state(strict=False)
        except (OSError, ValueError):
            return []
        if state.get('enabled') is not True:
            return []
        rules = state.get('rules')
        if not isinstance(rules, list) or not any(
            isinstance(rule, dict) and rule.get('enabled') is True for rule in rules
        ):
            return []
        if entries is None:
            return []

        moment = _now() if now is None else now
        events = []

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if _is_sleeping_entry(entry):
                continue
            approval_data = _entry_approval(entry)
            if not isinstance(approval_data, dict):
                continue
            approval_id = _approval_id_of(approval_data)
            if not approval_id:
                continue
            # B1391 safety: Antigravity full-card prompts MUST NEVER be auto-answered.
            if _is_show_whole(entry, approval_data):
                continue
            # Fail closed on explicitly non-actionable or unverified prompts.
            if approval_data.get('actionable') is False or approval_data.get('screen_verified') is False:
                continue
            pane = _entry_pane(entry)
            if not pane:
                continue
            tool = _approval_tool(approval_data)
            command_text = _approval_command_text(approval_data)
            if not tool or not command_text:
                continue

            thread = _entry_thread(entry)
            key = (pane, thread, approval_id)
            with self._lock:
                if key in self._seen:
                    continue

            project = _entry_project(entry)
            result = evaluate(project, tool, command_text, screen_verified=True, state=state)

            if result.get('conflict'):
                if not self._claim_key(key):
                    continue
                conflicting_ids = [str(rule_id) for rule_id in (result.get('rules') or []) if rule_id]
                summary = f'Skipped conflicting rules for {tool}'[:500]
                rule_label = (','.join(conflicting_ids) or 'conflict')[:200]
                self._call_auto_log(
                    auto_log_fn,
                    task=pane[:200],
                    summary=summary,
                    rule=rule_label,
                    status='conflict',
                )
                events.append({
                    'status': 'conflict',
                    'pane': pane,
                    'thread': thread,
                    'approval_id': approval_id,
                    'project': project,
                    'tool': tool,
                    'rules': conflicting_ids,
                    'summary': summary,
                    'at': moment,
                })
                continue

            if result.get('matched'):
                rule = result['rule']
                if not self._claim_key(key):
                    continue
                display_cmd = re.sub(r'[\r\n]+', ' ', command_text).strip()[:80]
                rule_label = f"{rule['tool']}:{rule['pattern']}"[:200]
                try:
                    respond_fn(entry, rule['choice'], approval_id)
                except Exception as exc:
                    LOG.warning('Approval rule auto-answer failed for %s: %s', pane, exc)
                    fail_summary = f'Failed to auto-answer {tool}: {display_cmd}'[:500]
                    self._call_auto_log(
                        auto_log_fn,
                        task=pane[:200],
                        summary=fail_summary,
                        rule=rule_label,
                        status='failed',
                    )
                    events.append({
                        'status': 'failed',
                        'pane': pane,
                        'thread': thread,
                        'approval_id': approval_id,
                        'project': project,
                        'tool': tool,
                        'rule_id': rule['id'],
                        'rule': rule_label,
                        'choice': rule['choice'],
                        'summary': fail_summary,
                        'error': str(exc) or type(exc).__name__,
                        'at': moment,
                    })
                    continue

                try:
                    record_hit(rule['id'])
                except (OSError, ValueError) as exc:
                    LOG.warning('Could not record hit for approval rule %s: %s', rule['id'], exc)

                summary = f'Auto-answered {tool}: {display_cmd}'[:500]
                self._call_auto_log(
                    auto_log_fn,
                    task=pane[:200],
                    summary=summary,
                    rule=rule_label,
                    status='applied',
                )
                if audit_fn is not None:
                    kind = 'approval.deny' if _choice_is_deny(rule['choice']) else 'approval.approve'
                    try:
                        audit_fn(
                            kind,
                            summary,
                            project=project,
                            pane=pane,
                            thread=thread,
                            rule_id=rule['id'],
                            tool=tool,
                            choice=rule['choice'],
                            via='approval_rule',
                        )
                    except Exception as exc:
                        LOG.warning('Approval rule audit_fn failed for %s: %s', pane, exc)
                events.append({
                    'status': 'applied',
                    'pane': pane,
                    'thread': thread,
                    'approval_id': approval_id,
                    'project': project,
                    'tool': tool,
                    'rule_id': rule['id'],
                    'rule': rule_label,
                    'choice': rule['choice'],
                    'summary': summary,
                    'at': moment,
                })

        return events


OBSERVER = ApprovalObserver()


def observe(entries, *, respond_fn, audit_fn=None, auto_log_fn=None, now=None):
    """Run the module-level ApprovalObserver against live entries."""
    return OBSERVER.observe(
        entries,
        respond_fn=respond_fn,
        audit_fn=audit_fn,
        auto_log_fn=auto_log_fn,
        now=now,
    )

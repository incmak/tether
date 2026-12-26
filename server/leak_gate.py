#!/usr/bin/env python3
"""Block pushes that contain private text, secrets, or an unexpected identity."""

import argparse
import fcntl
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile


GENERIC_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r'[/]home/', r'(?<![a-z0-9])ts\.net(?![a-z])', r'@gmail\.com',
))
_LEGACY_GENERIC = {b'/' + b'home/', rb'ts\.net', rb'@gmail\.com'}
_EMAIL_KEY = 'tether.pushEmail'
_PATTERN_KEY = 'tether.leakPattern'
_OBJECT_ID = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')
_PLAIN_DIFF = ('--no-color', '--no-textconv')
_HOOK_START = b'# >>> Tether leak check >>>'
_HOOK_END = b'# <<< Tether leak check <<<'
_REVIEW_GATE_END = b'# <<< Tether review gate <<<'
_LEGACY = rb'''# Blocks a push to the public repo when the new commits hold secrets, private text, or a non-noreply identity.
set -euo pipefail
OK_EMAIL=
LEAK_RE=
zero=0000000000000000000000000000000000000000
fail=0
while read -r _lref lsha _rref rsha; do
  [ "$lsha" = "$zero" ] && continue
  # Scan only commits GitHub does not have yet (a new tag or branch would otherwise rescan all history).
  if [ "$rsha" = "$zero" ]; then range="$lsha --not --remotes=origin"; else range="$rsha..$lsha"; fi
  [ -n "$(git rev-list $range)" ] || continue
  first=$(git rev-list --reverse $range | head -n 1)
  range="$first^..$lsha"; git rev-parse -q --verify "$first^" >/dev/null || range=$lsha
  bad=$(git log --format='%ae%n%ce' "$range" | sort -u | grep -vx "$OK_EMAIL" || true)
  [ -z "$bad" ] || { echo "pre-push: commits use a non-noreply identity: $bad" >&2; fail=1; }
  hits=$( { git log --format='%B' "$range"; git log -p --format= "$range" | grep -E '^\+' | grep -v '^+++'; } \
    | grep -Ein "$LEAK_RE" || true)
  [ -z "$hits" ] || { printf 'pre-push: private-looking text:\n%s\n' "$hits" >&2; fail=1; }
  gitleaks detect --log-opts="$range" --no-banner --redact >&2 || { echo "pre-push: gitleaks found a secret" >&2; fail=1; }
done
[ "$fail" = 0 ] || { echo "pre-push: push blocked. Fix the commits; do not use --no-verify." >&2; exit 1; }'''.split(b'\n')
# Consume escapes and bracket expressions before looking at grouping and alternation.
_ERE_TOKEN = re.compile(rb'\\.|\[\^?\]?(?:\[[.:=].*?[.:=]\]|\\.|[^\\\]])*\]|[()|]')


class GateRefused(Exception):
    """The leak check could not establish that the operation is safe."""


def _git(repo, *args, allowed=(0,)):
    try:
        result = subprocess.run(['git', *args], cwd=repo, capture_output=True)
    except OSError:
        raise GateRefused(f'Could not run git {args[0]}. Check Git and the repository.') from None
    if result.returncode not in allowed:
        raise GateRefused(f'git {args[0]} failed (exit {result.returncode}). Check the repository and push refs.')
    return result


def _config(repo, option, key, *, local=False):
    scope = ('--local',) if local else ()
    result = _git(repo, 'config', *scope, '--null', option, key, allowed=(0, 1))
    return result.stdout.removesuffix(b'\0').split(b'\0') if result.returncode == 0 else []


def matches_private_text(line, private_patterns=()):
    """Return whether a line matches a generic or configured pattern."""
    return any(pattern.search(line) for pattern in (*GENERIC_PATTERNS, *private_patterns))


def _added_lines(patch):
    """Yield the lines a patch adds. For a merge, only the lines that none of its parents has."""
    width = 0  # One marker column per parent; 0 outside a hunk.
    for line in patch.split(b'\n'):
        if line.startswith(b'diff '):
            width = 0
        elif line.startswith(b'@@'):
            width = len(line) - len(line.lstrip(b'@')) - 1
        elif width and line.startswith(b'+' * width):
            yield '+' + line[width:].decode(errors='replace')


def _scan_ref(repo, revisions, email, patterns, gitleaks):
    identities = _git(repo, 'log', '--format=%ae%n%ce', *revisions).stdout.splitlines()
    bad = sorted(set(identities) - {email})
    if bad:
        print('pre-push: commits use a non-noreply identity: ' + b'\n'.join(bad).decode(errors='replace'),
              file=sys.stderr)

    # gitleaks reads merges through git's remerge diff, and git has none for three or more parents.
    octopus = _git(repo, 'rev-list', '--min-parents=3', *revisions).stdout.split()
    if octopus:
        print('pre-push: the secret scan cannot read a merge of three or more commits. Merge one at a time: '
              + b' '.join(octopus).decode(), file=sys.stderr)

    messages = _git(repo, 'log', '--format=%B', *revisions).stdout
    # --cc also shows what a merge resolution adds itself.
    patch = _git(repo, 'log', '-p', '--cc', *_PLAIN_DIFF, '--format=', *revisions).stdout
    lines = messages.decode(errors='replace').split('\n')[:-1]
    lines.extend(_added_lines(patch))
    hits = [f'{number}:{line}' for number, line in enumerate(lines, 1) if matches_private_text(line, patterns)]
    if hits:
        print('pre-push: private-looking text:', *hits, sep='\n', file=sys.stderr)

    try:
        log_opts = ' '.join(('--diff-merges=remerge', *_PLAIN_DIFF, *revisions))
        result = subprocess.run([gitleaks, 'detect', f'--log-opts={log_opts}', '--no-banner', '--redact'],
                                cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except FileNotFoundError:
        print('pre-push: gitleaks is not installed, so the secret scan did not run.', file=sys.stderr)
        return False
    except OSError:
        print('pre-push: could not run gitleaks, so the secret scan did not run.', file=sys.stderr)
        return False
    sys.stderr.write(result.stdout.decode(errors='replace'))
    if result.returncode:
        print('pre-push: gitleaks found a secret', file=sys.stderr)
    return not (bad or octopus or hits or result.returncode)


def _push_refs(repo, stdin, gitleaks):
    emails = _config(repo, '--get', _EMAIL_KEY)
    if not emails or not emails[0]:
        raise GateRefused(f'Set the allowed push identity with `git config {_EMAIL_KEY} ADDRESS`.')
    try:
        patterns = tuple(re.compile(value.decode(errors='replace'), re.IGNORECASE)
                         for value in _config(repo, '--get-all', _PATTERN_KEY))
    except (re.error, OverflowError, RecursionError):
        raise GateRefused(f'Invalid regex in git config key {_PATTERN_KEY}.') from None

    failed = False
    for line in stdin:
        try:
            fields = re.split(r'[ \t]+', line.strip(' \t\n'))
            if len(fields) != 4:
                raise GateRefused('Invalid pre-push ref line.')
            _, local, _, remote = fields
            if not _OBJECT_ID.fullmatch(local) or not _OBJECT_ID.fullmatch(remote):
                raise GateRefused('Invalid object ID in a pre-push ref line.')
            if local == '0' * len(local):
                continue
            if remote == '0' * len(remote):
                revisions = (local, '--not', '--remotes=origin')
            else:
                revisions = (local, '--not', remote, '--remotes=origin')
            if not _git(repo, 'rev-list', *revisions).stdout:
                continue
            if not _scan_ref(repo, revisions, emails[0], patterns, gitleaks):
                failed = True
        except GateRefused as error:
            print(f'pre-push: {error}', file=sys.stderr)
            failed = True
    return failed


def pre_push(repo, stdin, gitleaks='gitleaks'):
    try:
        failed = _push_refs(repo, stdin, gitleaks)
    except (GateRefused, OSError) as error:
        print(f'pre-push: {error}', file=sys.stderr)
        failed = True
    if failed:
        print('pre-push: push blocked. Fix the commits; do not use --no-verify.', file=sys.stderr)
    return int(failed)


def _hook_block(gate, python):
    command = f'{shlex.quote(str(python))} -B {shlex.quote(str(gate))}'
    return _HOOK_START + b'\n' + f'''_tether_leak_refs=$(mktemp) || exit 1
if ! cat > "$_tether_leak_refs" || ! {command} pre-push "$@" < "$_tether_leak_refs"; then
    rm -f "$_tether_leak_refs"
    exit 1
fi
exec < "$_tether_leak_refs"
rm -f "$_tether_leak_refs" || exit 1
unset _tether_leak_refs
'''.encode() + _HOOK_END + b'\n'


def _hook_contents(original, gate, python, uninstall):
    lines = original.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.removesuffix(b'\n') == _HOOK_START]
    ends = [i for i, line in enumerate(lines) if line.removesuffix(b'\n') == _HOOK_END]
    if starts or ends:
        if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
            raise GateRefused('The pre-push hook has invalid leak check markers.')
        del lines[starts[0]:ends[0] + 1]
    contents = b''.join(lines)
    if uninstall:
        return contents
    if contents.startswith(b'#!'):
        shells = {b'sh', b'bash', b'dash', b'ash', b'ksh', b'mksh', b'zsh'}
        words = contents.split(b'\n', 1)[0][2:].split()
        interpreter = words[0].rsplit(b'/', 1)[-1] if words else b''
        if interpreter not in shells and not (interpreter == b'env' and shells.intersection(words[1:])):
            raise GateRefused('The pre-push hook must use a shell to run the leak check.')
    # Run before any other hook code: an earlier exit, exec or stdin read would skip the check.
    # The review gate block keeps its place first, so its stdin handoff stays intact.
    lines = contents.splitlines(keepends=True)
    if lines and not lines[-1].endswith(b'\n'):
        lines[-1] += b'\n'
    gate_ends = [i for i, line in enumerate(lines) if line.removesuffix(b'\n') == _REVIEW_GATE_END]
    if len(gate_ends) > 1:
        raise GateRefused('The pre-push hook has more than one review gate block.')
    if gate_ends:
        at = gate_ends[0] + 1
    else:
        at = 1 if lines and lines[0].startswith(b'#!') else 0
    return b''.join(lines[:at]) + _hook_block(gate, python) + b''.join(lines[at:])


def _split_alternatives(pattern):
    start = depth = 0
    for token in _ERE_TOKEN.finditer(pattern):
        if token[0] == b'(':
            depth += 1
        elif token[0] == b')':
            depth -= 1
        elif token[0] == b'|' and depth == 0:
            yield pattern[start:token.start()]
            start = token.end()
    yield pattern[start:]


def _legacy_config(original):
    lines = original.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.removesuffix(b'\n') == _LEGACY[0]:
            break
    else:
        return original, None, ()
    legacy = b''.join(lines[index:]).removesuffix(b'\n').split(b'\n')
    if legacy[:2] != _LEGACY[:2] or legacy[4:] != _LEGACY[4:]:
        raise GateRefused('The legacy block differs from the known version.')
    email = re.fullmatch(rb'''OK_EMAIL=([^\s'";|&<>`$()\\]+)''', legacy[2])
    pattern = re.fullmatch(rb"LEAK_RE='([^']*)'", legacy[3])
    if email is None or pattern is None:
        raise GateRefused('The legacy block differs from the known version.')
    terms = tuple(term for term in _split_alternatives(pattern[1]) if term not in _LEGACY_GENERIC)
    for term in terms:
        # GNU ERE word anchors and POSIX classes compile in Python but mean something else there.
        if re.search(rb'\\[<>]|\[[.:=]', term):
            raise GateRefused('A legacy LEAK_RE term uses ERE-only syntax. Rewrite it as a Python regex first.')
        try:
            re.compile(term.decode(errors='replace'), re.IGNORECASE)
        except (re.error, OverflowError, RecursionError):
            raise GateRefused('A legacy LEAK_RE term is not a valid Python regex. Fix the hook first.') from None
    return b''.join(lines[:index]), email[1], terms


def _migrate_config(repo, email, terms):
    emails = _config(repo, '--get', _EMAIL_KEY, local=True)
    if emails and emails[0] != email:
        raise GateRefused(f'The existing {_EMAIL_KEY} differs from the legacy identity.')
    existing = set(_config(repo, '--get-all', _PATTERN_KEY, local=True))
    if not emails:
        _git(repo, 'config', '--local', '--', _EMAIL_KEY, email)
    added = 0
    for term in terms:
        if term not in existing:
            _git(repo, 'config', '--local', '--add', '--', _PATTERN_KEY, term)
            existing.add(term)
            added += 1
    return int(not emails), added


def install_hook(repo, uninstall=False, gate=None, python=None):
    path = _git(repo, 'rev-parse', '--path-format=absolute', '--git-path', 'hooks').stdout
    hooks = Path(os.fsdecode(path.removesuffix(b'\n')))
    if not hooks.is_absolute():
        raise GateRefused('Git did not return an absolute hooks directory. Check the repository.')
    hook = hooks / 'pre-push'
    gate = Path(__file__).resolve() if gate is None else Path(gate).absolute()
    python = Path(sys.executable if python is None else python).absolute()
    hooks.mkdir(parents=True, exist_ok=True)
    with (hooks / '.tether-pre-push.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise GateRefused('Another installer holds the pre-push hook lock. Try again after it finishes.') from None
        try:
            info = hook.lstat()
        except FileNotFoundError:
            info = None
        if info is not None and not stat.S_ISREG(info.st_mode):
            raise GateRefused('The pre-push hook must be a regular file.')
        original = hook.read_bytes() if info is not None else b'#!/bin/sh\n'
        prior, email, terms = (original, None, ()) if uninstall else _legacy_config(original)
        contents = _hook_contents(prior, gate, python, uninstall)
        identities, patterns = _migrate_config(repo, email, terms) if email is not None else (0, 0)
        mode = stat.S_IMODE(info.st_mode) if info is not None else 0o755
        installed_mode = mode if uninstall else mode | stat.S_IXUSR
        changed = not (info is None and uninstall) and (info is None or contents != original or installed_mode != mode)
        if changed:
            with tempfile.NamedTemporaryFile(dir=hooks, prefix='.pre-push.', delete=False) as staged:
                temporary = Path(staged.name)
                try:
                    staged.write(contents)
                    os.fchmod(staged.fileno(), installed_mode)
                    staged.close()
                    os.replace(temporary, hook)
                finally:
                    temporary.unlink(missing_ok=True)
        print(f'Leak check: {int(changed)} hook updated, {identities} identity set, {patterns} private patterns added.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    push = commands.add_parser('pre-push')
    push.add_argument('remote')
    push.add_argument('url')
    hook = commands.add_parser('install-hook')
    hook.add_argument('--repo', type=Path, default=Path('.'))
    hook.add_argument('--uninstall', action='store_true')
    args = parser.parse_args(argv)
    if args.action == 'pre-push':
        return pre_push(Path('.'), sys.stdin)
    try:
        install_hook(args.repo, args.uninstall)
    except GateRefused as error:
        print(f'leak check: {error}', file=sys.stderr)
        return 1
    except OSError:
        print('leak check: Could not read or write the hook. Check the repository.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

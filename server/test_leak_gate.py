"""B584 leak check tests with disposable repositories and a fake scanner."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import redirect_stderr, redirect_stdout
import fcntl
import io
import os
import secrets
import shutil
import string
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import leak_gate
import review_gate


EMAIL = '123+test@users.noreply.example'
GIT_ENV = {
    'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': EMAIL,
    'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': EMAIL,
    'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
}
ZERO = '0' * 40
SCAN = '--diff-merges=remerge --no-color --no-textconv'
TAILNET = 'ts' + '.net'
HOME_PREFIX = '/' + 'home/'
GMAIL = '@gmail' + '.com'
START = b'# >>> Tether leak check >>>\n'
END = b'# <<< Tether leak check <<<\n'
LEGACY = rb'''# Blocks a push to the public repo when the new commits hold secrets, private text, or a non-noreply identity.
set -euo pipefail
OK_EMAIL=EMAIL_VALUE
LEAK_RE='PATTERN_VALUE'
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
[ "$fail" = 0 ] || { echo "pre-push: push blocked. Fix the commits; do not use --no-verify." >&2; exit 1; }
'''.replace(b'EMAIL_VALUE', EMAIL.encode()).replace(
    b'PATTERN_VALUE', b'|'.join((HOME_PREFIX.encode(), rb'ts\.net', rb'@gmail\.com', b'acmecorp',
                               rb'(example|sample)[|]branch', rb'word\|word', b'acmecorp')))


class PatternTest(unittest.TestCase):
    def test_tailnet_host_boundaries(self):
        for value in ('par' + TAILNET + 'loc', 'resul' + TAILNET + 'work',
                      'hos' + TAILNET, 'pos' + TAILNET + 'work', 'x' + TAILNET,
                      'self.' + TAILNET + 'loc', 'x.' + TAILNET + 'work', '/' + TAILNET + 'flix'):
            with self.subTest(value=value):
                self.assertFalse(leak_gate.matches_private_text(value))
        for value in (f'host.tail1234.{TAILNET}', f'user@x.{TAILNET}', f'https://x.{TAILNET}/chat/',
                      f"'x.{TAILNET}'", f'{TAILNET} and more', f'X.{TAILNET.upper()}', f'x.{TAILNET}_y',
                      f'x.{TAILNET}1', f'x.<{TAILNET}>1', f'x.{TAILNET}:443', f'<tailnet>.<{TAILNET}>'):
            with self.subTest(value=value):
                self.assertTrue(leak_gate.matches_private_text(value))

    def test_home_and_email_patterns_are_case_insensitive(self):
        for value in (HOME_PREFIX.upper() + 'sample', 'user' + GMAIL.upper()):
            with self.subTest(value=value):
                self.assertTrue(leak_gate.matches_private_text(value))
        self.assertFalse(leak_gate.matches_private_text('user@example.invalid'))


class GitCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='leak gate ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        environment = patch.dict(os.environ, GIT_ENV)
        environment.start()
        self.addCleanup(environment.stop)
        self.git('init', '-q', '--initial-branch=main', '--template=')
        self.hook = self.repo / '.git' / 'hooks' / 'pre-push'

    def git(self, *args, check=True):
        return subprocess.run(['git', *args], cwd=self.repo, check=check, capture_output=True,
                              text=True, timeout=10)

    def commit(self, message, data=b'ordinary text\n'):
        (self.repo / 'sample.txt').write_bytes(data)
        self.git('add', 'sample.txt')
        self.git('commit', '-qm', message, '--allow-empty')
        return self.git('rev-parse', 'HEAD').stdout.strip()

    def install(self, **options):
        with redirect_stdout(io.StringIO()) as output:
            leak_gate.install_hook(self.repo, **options)
        return output.getvalue()

    def put_hook(self, body):
        self.hook.parent.mkdir(exist_ok=True)
        self.hook.write_bytes(body)
        self.hook.chmod(0o751)


class InstallerTest(GitCase):
    def test_fresh_hook_and_uninstall(self):
        self.assertIn('1 hook updated', self.install())
        script = self.hook.read_bytes()
        self.assertTrue(script.startswith(b'#!/bin/sh\n' + START))
        self.assertTrue(script.endswith(END))
        self.assertTrue(self.hook.stat().st_mode & 0o100)
        self.assertIn('0 hook updated', self.install())
        self.assertEqual(self.hook.read_bytes(), script)
        self.install(uninstall=True)
        self.assertEqual(self.hook.read_bytes(), b'#!/bin/sh\n')

    def test_existing_review_gate_stays_first_and_unchanged(self):
        self.put_hook(b'#!/bin/sh\n# Another check\n')
        review_gate.install_hook(self.repo, store=self.root / 'review-store')
        original = self.hook.read_bytes()
        self.assertTrue(original.startswith(b'#!/bin/sh\n# >>> Tether review gate'))
        self.install()
        gate = original.removesuffix(b'# Another check\n')
        updated = self.hook.read_bytes()
        self.assertTrue(updated.startswith(gate + START))
        self.assertTrue(updated.endswith(END + b'# Another check\n'))
        self.assertEqual(self.hook.stat().st_mode & 0o777, 0o751)
        self.install(uninstall=True)
        self.assertEqual(self.hook.read_bytes(), original)

    def test_legacy_migrates_once_with_no_private_output(self):
        prefix = b'#!/usr/bin/env bash\n# Another check\n'
        self.put_hook(prefix + LEGACY.removesuffix(b'\n'))
        self.git('config', '--add', 'tether.leakPattern', 'acmecorp')
        output = self.install()
        self.assertIn('1 identity set, 2 private patterns added', output)
        self.assertNotIn(EMAIL, output)
        self.assertNotIn('acmecorp', output)
        updated = self.hook.read_bytes()
        self.assertTrue(updated.startswith(b'#!/usr/bin/env bash\n' + START))
        self.assertTrue(updated.endswith(END + b'# Another check\n'))
        self.assertNotIn(LEGACY.splitlines()[0], updated)
        self.assertEqual(self.git('config', '--local', '--get', 'tether.pushEmail').stdout.strip(), EMAIL)
        self.assertEqual(self.git('config', '--local', '--get-all', 'tether.leakPattern').stdout.splitlines(),
                         ['acmecorp', '(example|sample)[|]branch', r'word\|word'])
        config = (self.repo / '.git' / 'config').read_bytes()
        before = self.hook.stat()
        self.assertIn('0 hook updated, 0 identity set, 0 private patterns added', self.install())
        self.assertEqual(self.hook.read_bytes(), updated)
        self.assertEqual(self.hook.stat().st_ino, before.st_ino)
        self.assertEqual((self.repo / '.git' / 'config').read_bytes(), config)
        self.install(uninstall=True)
        self.assertEqual(self.hook.read_bytes(), prefix)
        self.assertEqual((self.repo / '.git' / 'config').read_bytes(), config)

    def test_changed_legacy_block_refuses_without_changes(self):
        original = b'#!/bin/bash\n' + LEGACY.replace(b'fail=0', b'fail=1')
        self.put_hook(original)
        config = (self.repo / '.git' / 'config').read_bytes()
        with self.assertRaisesRegex(leak_gate.GateRefused, 'legacy block differs from the known version'):
            self.install()
        self.assertEqual(self.hook.read_bytes(), original)
        self.assertEqual((self.repo / '.git' / 'config').read_bytes(), config)

    def test_legacy_term_that_python_cannot_compile_refuses_without_changes(self):
        original = b'#!/bin/bash\n' + LEGACY.replace(b'acmecorp', b'x{2,1}', 1)
        self.put_hook(original)
        config = (self.repo / '.git' / 'config').read_bytes()
        with self.assertRaisesRegex(leak_gate.GateRefused, 'not a valid Python regex'):
            self.install()
        self.assertEqual(self.hook.read_bytes(), original)
        self.assertEqual((self.repo / '.git' / 'config').read_bytes(), config)

    def test_legacy_term_with_ere_only_syntax_refuses_without_changes(self):
        for term in (rb'\<word\>', b'[[:alpha:]]x'):
            with self.subTest(term=term):
                original = b'#!/bin/bash\n' + LEGACY.replace(b'acmecorp', term, 1)
                self.put_hook(original)
                config = (self.repo / '.git' / 'config').read_bytes()
                with self.assertRaisesRegex(leak_gate.GateRefused, 'ERE-only syntax'):
                    self.install()
                self.assertEqual(self.hook.read_bytes(), original)
                self.assertEqual((self.repo / '.git' / 'config').read_bytes(), config)

    def test_conflicting_identity_refuses_without_changes(self):
        original = b'#!/bin/bash\n' + LEGACY
        self.put_hook(original)
        self.git('config', 'tether.pushEmail', 'someone@example.invalid')
        config = (self.repo / '.git' / 'config').read_bytes()
        with self.assertRaisesRegex(leak_gate.GateRefused, r'tether\.pushEmail differs'):
            self.install()
        self.assertEqual(self.hook.read_bytes(), original)
        self.assertEqual((self.repo / '.git' / 'config').read_bytes(), config)

    def test_uninstall_ignores_legacy_block(self):
        original = b'#!/bin/bash\n' + LEGACY
        self.put_hook(original)
        self.assertIn('0 hook updated', self.install(uninstall=True))
        self.assertEqual(self.hook.read_bytes(), original)
        self.assertEqual(self.git('config', '--get', 'tether.pushEmail', check=False).returncode, 1)

    def test_symlink_hook_refuses(self):
        self.put_hook(b'#!/bin/sh\n')
        target = self.root / 'target'
        self.hook.rename(target)
        self.hook.symlink_to(target)
        with self.assertRaisesRegex(leak_gate.GateRefused, 'must be a regular file'):
            self.install()
        self.assertTrue(self.hook.is_symlink())
        self.assertEqual(target.read_bytes(), b'#!/bin/sh\n')

    def test_non_shell_shebang_refuses(self):
        original = b'#!/usr/bin/env python3\n'
        self.put_hook(original)
        with self.assertRaisesRegex(leak_gate.GateRefused, 'must use a shell'):
            self.install()
        self.assertEqual(self.hook.read_bytes(), original)

    def test_shared_hook_lock_blocks_install(self):
        self.put_hook(b'#!/bin/sh\n')
        with (self.hook.parent / '.tether-pre-push.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(leak_gate.GateRefused, 'holds the pre-push hook lock'):
                self.install()
        self.assertEqual(self.hook.read_bytes(), b'#!/bin/sh\n')


class PushTest(GitCase):
    def setUp(self):
        super().setUp()
        self.remote = self.root / 'remote.git'
        self.git('init', '-q', '--bare', '--template=', str(self.remote))
        self.git('remote', 'add', 'origin', str(self.remote))
        self.git('config', 'tether.pushEmail', EMAIL)
        self.fake = self.root / 'gitleaks'
        self.fake.write_text('''#!/bin/sh
printf '%s\\n' "$@" >> "${0%/*}/scan-args"
if [ -f "${0%/*}/scan-fails" ]; then
    echo 'Scanner output'
    exit 1
fi
''')
        self.fake.chmod(0o700)
        self.scan_log = self.root / 'scan-args'
        environment = patch.dict(os.environ, {'PATH': str(self.root) + os.pathsep + os.environ['PATH']})
        environment.start()
        self.addCleanup(environment.stop)
        self.install()

    def push(self, *refs, blocked_by=None):
        result = self.git('push', 'origin', *(refs or ('main',)), check=False)
        if blocked_by is None:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertIn(blocked_by, result.stderr)
            self.assertIn('push blocked. Fix the commits; do not use --no-verify.', result.stderr)
        return result

    def test_python_attribute_pushes(self):
        tip = self.commit('Read URL attributes', f'value = par{TAILNET}loc\nother = resul{TAILNET}work\n'.encode())
        self.push()
        self.assertEqual(self.scan_log.read_text().splitlines(),
                         ['detect', f'--log-opts={SCAN} {tip} --not --remotes=origin', '--no-banner', '--redact'])

    def test_tailnet_host_refuses_and_reports_added_line(self):
        self.commit('Add a host', f'host = "host.tail1234.{TAILNET}"\n'.encode())
        result = self.push(blocked_by='private-looking text:')
        self.assertIn(f'3:+host = "host.tail1234.{TAILNET}"', result.stderr)

    def test_private_term_in_message_refuses(self):
        self.git('config', '--add', 'tether.leakPattern', 'acmecorp')
        self.commit('Mention ACMECORP')
        result = self.push(blocked_by='private-looking text:')
        self.assertIn('1:Mention ACMECORP', result.stderr)

    def test_wrong_author_and_committer_refuse(self):
        for key in ('GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_EMAIL'):
            with self.subTest(key=key), patch.dict(os.environ, {key: f'{key}@example.invalid'}):
                self.commit('Change identity')
                result = self.push(blocked_by='commits use a non-noreply identity:')
                self.assertIn(f'{key}@example.invalid', result.stderr)

    def test_gitleaks_failure_refuses(self):
        (self.root / 'scan-fails').touch()
        self.commit('Add ordinary text')
        result = self.push(blocked_by='gitleaks found a secret')
        self.assertIn('Scanner output', result.stderr)
        self.assertNotIn('Scanner output', result.stdout)

    def test_new_branch_scans_only_new_commits(self):
        self.commit('Existing marker')
        self.push()
        self.scan_log.unlink()
        self.git('config', '--add', 'tether.leakPattern', 'Existing marker')
        self.push('main:refs/heads/old-tip')
        self.assertFalse(self.scan_log.exists())
        new = self.commit('New topic')
        self.push('main:refs/heads/topic')
        self.assertIn(f'--log-opts={SCAN} {new} --not --remotes=origin', self.scan_log.read_text().splitlines())

    def test_existing_branch_scans_only_new_commits(self):
        old = self.commit('Existing marker')
        self.push()
        self.git('config', '--add', 'tether.leakPattern', 'Existing marker')
        new = self.commit('New change')
        self.push()
        self.assertIn(f'--log-opts={SCAN} {new} --not {old} --remotes=origin', self.scan_log.read_text().splitlines())

    def merge_origin_main(self, *, existing_branch=False):
        self.commit('Common base')
        self.git('branch', 'topic')
        with patch.dict(os.environ, {'GIT_AUTHOR_EMAIL': 'old@example.invalid',
                                     'GIT_COMMITTER_EMAIL': 'old@example.invalid'}):
            self.commit('Existing private message', b'Existing private line\n')
        self.git('push', '--no-verify', 'origin', 'main')
        self.git('config', '--add', 'tether.leakPattern', 'Existing private')
        self.git('switch', 'topic')
        topic = self.commit('Topic change')
        if existing_branch:
            self.push('topic')
            self.scan_log.unlink()
        self.git('merge', '--no-edit', 'origin/main')
        return topic, self.git('rev-parse', 'HEAD').stdout.strip()

    def test_existing_branch_merge_scans_only_new_commits(self):
        topic, merge = self.merge_origin_main(existing_branch=True)
        self.push('topic')
        self.assertEqual(self.scan_log.read_text().splitlines(),
                         ['detect', f'--log-opts={SCAN} {merge} --not {topic} --remotes=origin', '--no-banner', '--redact'])

    def test_new_branch_merge_scans_only_new_commits(self):
        _, merge = self.merge_origin_main()
        self.push('topic')
        self.assertEqual(self.scan_log.read_text().splitlines(),
                         ['detect', f'--log-opts={SCAN} {merge} --not --remotes=origin', '--no-banner', '--redact'])

    def test_merge_with_new_disallowed_identity_refuses(self):
        self.merge_origin_main(existing_branch=True)
        with patch.dict(os.environ, {'GIT_AUTHOR_EMAIL': 'new@example.invalid'}):
            self.commit('New commit with different identity', b'Existing private line\n')
        result = self.push('topic', blocked_by='commits use a non-noreply identity:')
        self.assertIn('new@example.invalid', result.stderr)
        self.assertNotIn('old@example.invalid', result.stderr)

    def test_merge_with_new_private_added_line_refuses(self):
        self.merge_origin_main(existing_branch=True)
        line = HOME_PREFIX + 'sample/settings'
        self.commit('New commit with a path', f'Existing private line\n{line}\n'.encode())
        result = self.push('topic', blocked_by='private-looking text:')
        self.assertIn(f':+{line}', result.stderr)
        self.assertNotIn('Existing private', result.stderr)

    def conflicting_merge(self, resolution, *, theirs=b'their line\n'):
        """Push two branches that change the same file, then merge them with this resolution."""
        self.commit('Common base')
        self.git('branch', 'topic')
        self.commit('Main change', theirs)
        self.git('push', '--no-verify', 'origin', 'main')
        self.git('switch', 'topic')
        self.commit('Topic change', b'our line\n')
        self.push('topic')
        self.assertEqual(self.git('merge', 'main', check=False).returncode, 1)
        return self.commit('Merge main', resolution)

    def test_line_that_only_the_merge_adds_refuses_once(self):
        line = HOME_PREFIX + 'sample/settings'
        self.conflicting_merge(f'our line\n{line}\n'.encode())
        result = self.push('topic', blocked_by='private-looking text:')
        self.assertEqual(result.stderr.count(line), 1, result.stderr)
        self.assertIn(f':+{line}', result.stderr)

    def test_merge_that_keeps_a_parent_line_passes(self):
        line = f'x.{TAILNET}\n'.encode()
        self.conflicting_merge(line + b'our line\n', theirs=line)
        self.push('topic')

    def test_added_line_that_starts_with_plus_refuses(self):
        self.commit('Add a diff excerpt', f'++ {HOME_PREFIX}sample\n'.encode())
        self.push(blocked_by='private-looking text:')

    def test_colored_git_output_still_refuses(self):
        self.git('config', 'color.ui', 'always')
        self.commit('Add a host', f'x.{TAILNET}\n'.encode())
        self.push(blocked_by='private-looking text:')

    def test_octopus_merge_refuses(self):
        self.commit('Common base')
        for branch in ('one', 'two'):
            self.git('switch', '-qc', branch, 'main')
            (self.repo / branch).write_text(branch)
            self.git('add', branch)
            self.git('commit', '-qm', branch)
        self.git('switch', '-q', 'main')
        (self.repo / 'main-file').write_text('main')
        self.git('add', 'main-file')
        self.git('commit', '-qm', 'Main change')
        self.git('merge', '-qm', 'Merge both', 'one', 'two')
        self.push(blocked_by='cannot read a merge of three or more commits')

    @unittest.skipUnless(shutil.which('gitleaks'), 'needs gitleaks')
    def test_real_gitleaks_reads_a_secret_that_only_the_merge_adds(self):
        self.fake.unlink()
        token = 'ghp_' + ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(36))
        self.conflicting_merge(f'token = "{token}"\n'.encode())
        result = self.push('topic', blocked_by='gitleaks found a secret')
        self.assertNotIn(token, result.stderr)

    def test_deleted_branch_does_not_scan(self):
        self.commit('Add ordinary text')
        self.push('main:refs/heads/topic')
        self.scan_log.unlink()
        self.push(':refs/heads/topic')
        self.assertFalse(self.scan_log.exists())

    def test_missing_or_empty_email_refuses(self):
        self.commit('Add ordinary text')
        self.git('config', '--unset', 'tether.pushEmail')
        self.push(blocked_by='git config tether.pushEmail ADDRESS')
        self.git('config', 'tether.pushEmail', '')
        self.push(blocked_by='git config tether.pushEmail ADDRESS')

    def test_bad_regex_refuses_without_echoing_it(self):
        self.commit('Add ordinary text')
        self.git('config', '--add', 'tether.leakPattern', 'acmecorp(')
        result = self.push(blocked_by='Invalid regex in git config key tether.leakPattern')
        self.assertNotIn('acmecorp', result.stderr)

    def test_following_hook_can_read_refs(self):
        tip = self.commit('Add ordinary text')
        with self.hook.open('ab') as hook:
            hook.write(b'cat > received-refs\n')
        self.push()
        self.assertEqual((self.repo / 'received-refs').read_text(), f'refs/heads/main {tip} refs/heads/main {ZERO}\n')

    def test_check_runs_before_an_early_exit_in_the_hook(self):
        self.install(uninstall=True)
        self.put_hook(b'#!/bin/sh\nexit 0\n')
        self.install()
        self.commit('Add a host', f'host = "x.{TAILNET}"\n'.encode())
        self.push(blocked_by='private-looking text:')

    def test_malformed_ref_lines_refuse(self):
        tip = self.commit('Add ordinary text')
        for line in (f'local {tip} remote', f'local {tip} remote {"g" * 40}', f'local {tip[:39]} remote {ZERO}'):
            with self.subTest(line=line), redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(leak_gate.pre_push(self.repo, [line]), 1)
                self.assertIn('pre-push ref line', errors.getvalue())

    def test_missing_gitleaks_refuses(self):
        tip = self.commit('Add ordinary text')
        with redirect_stderr(io.StringIO()) as errors:
            result = leak_gate.pre_push(self.repo, [f'local {tip} remote {ZERO}'], self.root / 'missing')
        self.assertEqual(result, 1)
        self.assertIn('gitleaks is not installed, so the secret scan did not run', errors.getvalue())

    def test_git_error_refuses_and_next_ref_still_runs(self):
        tip = self.commit('Add ordinary text', b'invalid byte: \xff\n')
        with redirect_stderr(io.StringIO()) as errors:
            result = leak_gate.pre_push(self.repo, [f'local {"f" * 40} remote {ZERO}', f'local {tip} remote {ZERO}'])
        self.assertEqual(result, 1)
        self.assertIn('git rev-list failed', errors.getvalue())
        self.assertIn(f'--log-opts={SCAN} {tip} --not --remotes=origin', self.scan_log.read_text().splitlines())

"""How the commit-msg gate reads a message that Git still cleans up: comments, scissors, verbose diffs and --cleanup.

These tests make hundreds of real commits. They have their own module, so the two halves of the commit-msg tests run at
the same time and each stays far from the module limit (B1859)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import shlex
import string
import unittest

import stamp

from test_commit_msg_hook import HookRepo, SCISSORS, STAMP


class CommitMsgCleanup(HookRepo):
    def test_verbose_whitespace_with_v_scissors_keeps_the_stamp_above(self):
        self.git('config', 'core.commentChar', 'V')
        self.install()
        editor = self.root / 'editor'
        self.env['GIT_EDITOR'] = str(editor)
        for mode in ('observe', 'enforce'):
            self.mode(mode)
            for count in (1, 2):
                with self.subTest(mode=mode, malformed_below=count):
                    self.write_file(f'{mode}-{count}')
                    bad = shlex.join(['Verified: bad'] * count)
                    self.script(editor, f'''
{{ printf '%s\\n\\n' subject {shlex.quote(STAMP)}; cat "$1";
   printf '%s\\n' {bad}; }} > "$1.new"
mv "$1.new" "$1"''')
                    result = self.git('commit', '-v', '--cleanup=whitespace', check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(stamp.message_status(self.git('log', '-1', '--format=%B').stdout), 'verified')
                    row = self.rows()[-1]
                    self.assertEqual((row['verdict'], row['reason']), ('unknown', 'cleanup'))

    def test_cleanup_matrix_never_blocks_a_stamp_or_autosquash_subject(self):
        self.commit('-m', 'base')
        self.mode('enforce')
        self.install()
        editor = self.root / 'editor'
        self.env['GIT_EDITOR'] = str(editor)
        prepare = self.hooks / 'prepare-commit-msg'
        for char, changes_config in (('#', False), (';', False), ('V', False), ('f', False), (';', True)):
            if changes_config:
                self.script(prepare, "git config core.commentChar '#'")
            scissors = char + SCISSORS[1:]
            messages = {'above': ('subject', STAMP, scissors, 'Verified: bad'),
                        'below': ('subject', scissors, STAMP), 'unstamped': ('subject',)}
            for cleanup in ('default', 'strip', 'whitespace', 'verbatim', 'scissors'):
                for verbose in (False, True):
                    for kind in ('above', 'below', 'unstamped', 'fixup'):
                        with self.subTest(char=char, changes_config=changes_config, cleanup=cleanup,
                                          verbose=verbose, message=kind):
                            self.git('config', 'core.commentChar', char)
                            # A configured 'f' can strip the entire fixup subject.
                            args = [f'--cleanup={cleanup}', '--allow-empty-message']
                            if verbose:
                                args.append('-v')
                            if kind == 'fixup':
                                args.append('--fixup=HEAD')
                            else:
                                self.script(editor, f'printf "%s\\n\\n" {shlex.join(messages[kind])} > "$1"')
                            result = self.commit(*args, check=False)
                            if result.returncode:
                                # Git without the hook is the oracle for a candidate the gate refused.
                                self.git('config', 'core.commentChar', char)
                                self.commit(*args, '--no-verify')
                            body = self.git('log', '-1', '--format=%B').stdout
                            if (stamp.message_status(body) != 'missing'
                                    or body.startswith(('fixup! ', 'squash! ', 'amend! '))):
                                self.assertEqual(result.returncode, 0, result.stderr)
                            if char == '#' and cleanup == 'default' and kind == 'fixup' and not verbose:
                                row = self.rows()[-1]
                                self.assertEqual((row['verdict'], row['reason']), ('skip', 'fixup'))

    def test_verbose_commit_with_stamp_below_scissors_is_unknown(self):
        self.install()
        self.write_file('one')
        editor = self.root / 'editor'
        self.env['GIT_EDITOR'] = self.script(editor, f'''
{{ printf '%s\\n\\n%s\\n' 'above' {shlex.quote(STAMP)}; cat "$1"; }} > "$1.new"
mv "$1.new" "$1"''')
        self.git('commit', '-v')
        self.assertIn(STAMP, self.git('log', '-1', '--format=%B').stdout)
        self.write_file('two')
        self.script(editor, f'''
{{ printf 'below\\n'; cat "$1"; printf '%s\\n' {shlex.quote(STAMP)}; }} > "$1.new"
mv "$1.new" "$1"''')
        self.git('commit', '-v')
        self.assertNotIn(STAMP, self.git('log', '-1', '--format=%B').stdout)
        self.assertEqual([(row['verdict'], row['reason']) for row in self.rows()],
                         [('pass', ''), ('unknown', 'cleanup')])
        self.mode('enforce')
        self.write_file('three')
        self.git('commit', '-v')
        self.assertNotIn(STAMP, self.git('log', '-1', '--format=%B').stdout)
        self.assertEqual((self.rows()[-1]['verdict'], self.rows()[-1]['reason']), ('unknown', 'cleanup'))

    def test_literal_scissors_and_instruction_in_message_preserve_stamp(self):
        self.mode('enforce')
        self.install()
        for scissors in (SCISSORS, 'X' + SCISSORS[1:]):
            literal = scissors + '\n' + scissors[0] + ' Do not modify or remove the line above.'
            self.commit('-m', 'subject', '-m', literal, '-m', STAMP)
            self.assertIn(STAMP, self.git('log', '-1', '--format=%B').stdout)
        self.assertEqual([(row['verdict'], row['reason']) for row in self.rows()],
                         [('unknown', 'cleanup'), ('pass', '')])

    def test_leading_comment_and_fixup_subject_disagree(self):
        self.mode('enforce')
        self.install()
        self.commit('--no-verbose', '--cleanup=default', '-m', '# actual subject', '-m', 'fixup! base')
        self.assertEqual(self.git('log', '-1', '--format=%s').stdout.strip(), '# actual subject')
        row, = self.rows()
        self.assertEqual((row['verdict'], row['reason']), ('unknown', 'cleanup'))

    def test_prepare_hook_can_change_verbose_config_after_git_reads_it(self):
        self.mode('enforce')
        self.install()
        self.git('config', 'commit.verbose', 'false')
        self.script(self.hooks / 'prepare-commit-msg', 'git config commit.verbose true')
        self.commit('-m', 'subject', '-m', SCISSORS, '-m', STAMP)
        self.assertEqual(self.git('config', 'commit.verbose').stdout.strip(), 'true')
        self.assertIn(STAMP, self.git('log', '-1', '--format=%B').stdout)
        row, = self.rows()
        self.assertEqual((row['verdict'], row['reason']), ('unknown', 'cleanup'))

    def test_prepare_hook_can_change_comment_char_after_git_reads_it(self):
        self.mode('enforce')
        self.install()
        self.script(self.hooks / 'prepare-commit-msg', "git config core.commentChar '#'")
        for before in (';', '!'):
            for options in ((), ('--no-verbose',)):
                with self.subTest(before=before, options=options):
                    self.git('config', 'core.commentChar', before)
                    result = self.commit(*options, '-m', 's', '-m', SCISSORS, '-m', STAMP, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(STAMP, self.git('log', '-1', '--format=%B').stdout)
                    row = self.rows()[-1]
                    self.assertEqual((row['verdict'], row['reason']), ('unknown', 'cleanup'))

    def test_editor_comment_char_can_differ_from_config_seen_by_hook(self):
        self.commit('-m', 'base')
        self.mode('enforce')
        self.install()
        self.script(self.hooks / 'prepare-commit-msg', "git config core.commentChar '#'")
        for char, subject in ((';', 'fixup! base'), ('!', 'squash! base'), ('V', 'amend! base')):
            with self.subTest(char=char, subject=subject):
                self.git('config', 'core.commentChar', char)
                message = f'{char} comment\n{subject}\n'
                self.env['GIT_EDITOR'] = self.script(self.root / 'editor',
                                                     f'printf %s {shlex.quote(message)} > "$1"')
                result = self.commit('--cleanup=strip', check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.git('log', '-1', '--format=%s').stdout.strip(), subject)
                row = self.rows()[-1]
                self.assertIn((row['verdict'], row['reason']), (('unknown', 'cleanup'), ('skip', 'fixup')))

    def test_messages_with_common_line_starts_keep_normal_verdicts(self):
        self.install()
        body = 'Body text\nMore details\n- one\n* two\n1. three'
        self.commit('-m', 'subject', '-m', body, '-m', STAMP)
        self.commit('-m', 'subject', '-m', body)
        self.mode('enforce')
        result = self.commit('-m', 'subject', '-m', body, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.commit('-m', 'fixup! base', '-m', body)
        self.assertEqual([row['verdict'] for row in self.rows()[:3]], ['pass', 'would_block', 'block'])
        row = self.rows()[-1]
        self.assertEqual((row['verdict'], row['reason']), ('skip', 'fixup'))

    def test_many_line_start_characters_do_not_change_the_verdict(self):
        self.mode('enforce')
        self.install()
        starts = string.ascii_letters + string.digits + '-*+'
        body = '\n'.join(char + ' text' for char in starts)
        self.commit('-m', body, '-m', STAMP)
        self.assertNotEqual(self.commit('-m', body, check=False).returncode, 0)
        self.assertEqual([(row['verdict'], row['reason']) for row in self.rows()],
                         [('pass', ''), ('block', 'no-line')])

    def test_plain_and_verbose_editor_commits_pass_or_block_without_unknown(self):
        self.mode('enforce')
        self.install()
        editor = self.root / 'editor'
        self.env['GIT_EDITOR'] = str(editor)
        for verbose in ((), ('-v',)):
            for stamped in (False, True):
                with self.subTest(verbose=verbose, stamped=stamped):
                    message = f'editor subject\n\n{STAMP}\n' if stamped else 'editor subject\n'
                    self.script(editor, f'printf %s {shlex.quote(message)} > "$1.new"\n'
                                        'cat "$1" >> "$1.new"\nmv "$1.new" "$1"')
                    self.write_file(str((verbose, stamped)))
                    result = self.commit(*verbose, check=False)
                    self.assertEqual(result.returncode == 0, stamped, result.stderr)
                    self.assertEqual(self.rows()[-1]['verdict'], 'pass' if stamped else 'block')

    def test_verbose_cleanup_strips_comments_only_in_strip_mode(self):
        self.mode('enforce')
        self.install()
        message = ('# actual subject', 'fixup! replacement', SCISSORS, STAMP)
        self.env['GIT_EDITOR'] = self.script(
            self.root / 'editor', f'printf "%s\\n\\n" {shlex.join(message)} > "$1"')
        self.commit('-v', '--cleanup=whitespace')
        self.assertEqual(self.git('log', '-1', '--format=%B').stdout.strip(), '# actual subject\n\nfixup! replacement')
        self.commit('-v', '--cleanup=strip')
        self.assertEqual(self.git('log', '-1', '--format=%B').stdout.strip(), 'fixup! replacement')
        self.assertEqual([(row['verdict'], row['reason']) for row in self.rows()], [('unknown', 'cleanup')] * 2)

    def test_cleanup_disagreement_ignores_git_options_and_config(self):
        self.mode('enforce')
        self.install()
        for subject in ('-v', '--cleanup=strip'):
            self.commit('-m', subject, '-m', SCISSORS, '-m', STAMP)
            self.assertEqual((self.rows()[-1]['verdict'], self.rows()[-1]['reason']), ('unknown', 'cleanup'))
        (self.repo / '-v').touch()
        self.git('add', '--', '-v')
        self.commit('-m', 's', '-m', SCISSORS, '-m', STAMP, '--', '-v')
        self.assertEqual((self.rows()[-1]['verdict'], self.rows()[-1]['reason']), ('unknown', 'cleanup'))
        for options in (('-v', '-m', 's'), ('-vm', 's'), ('-qvms',), ('--no-verbose', '-vm', 's')):
            with self.subTest(options=options):
                self.commit(*options, '-m', SCISSORS, '-m', STAMP)
                self.assertEqual(self.git('log', '-1', '--format=%B').stdout.strip(), 's')
                self.assertEqual((self.rows()[-1]['verdict'], self.rows()[-1]['reason']), ('unknown', 'cleanup'))
        for global_options in (('-c', 'commit.verbose=true'),
                               ('-C', str(self.repo), '--git-dir=.git', '--work-tree', str(self.repo),
                                '--namespace', 'example', '--no-pager', '--literal-pathspecs', '-p',
                                '-c', 'commit.verbose=true')):
            with self.subTest(global_options=global_options):
                args = (*global_options, 'commit', '--allow-empty', '-m', 's', '-m', SCISSORS, '-m', STAMP)
                self.git(*args)
                self.assertEqual(self.git('log', '-1', '--format=%B').stdout.strip(), 's')
                self.assertEqual((self.rows()[-1]['verdict'], self.rows()[-1]['reason']), ('unknown', 'cleanup'))
        self.git('config', 'commit.verbose', 'true')
        self.commit('-v', '--no-verbose', '-m', 's', '-m', SCISSORS, '-m', STAMP)
        self.assertIn(STAMP, self.git('log', '-1', '--format=%B').stdout)
        self.assertEqual((self.rows()[-1]['verdict'], self.rows()[-1]['reason']), ('unknown', 'cleanup'))
        self.git('config', 'commit.cleanup', 'strip')
        self.commit('--no-verbose', '-m', '# hidden', '-m', 'fixup! base')
        self.assertEqual((self.rows()[-1]['verdict'], self.rows()[-1]['reason']), ('unknown', 'cleanup'))
        self.commit('--no-verbose', '--cleanup=strip', '-m', '# hidden', '-m', 'fixup! base')
        self.assertEqual(self.git('log', '-1', '--format=%s').stdout.strip(), 'fixup! base')
        self.assertEqual((self.rows()[-1]['verdict'], self.rows()[-1]['reason']), ('unknown', 'cleanup'))
        self.commit('-m', 's', '-m', SCISSORS, '-m', STAMP, '--cleanup=whitespace', '--no-cleanup', '--no-verbose')
        self.assertIn(STAMP, self.git('log', '-1', '--format=%B').stdout)
        self.assertEqual((self.rows()[-1]['verdict'], self.rows()[-1]['reason']), ('unknown', 'cleanup'))

    def test_unresolved_cleanup_lets_alias_and_verbatim_through(self):
        self.mode('enforce')
        self.install()
        for command in (('-c', 'alias.ci=commit', 'ci'), ('commit', '--cleanup=verbatim')):
            with self.subTest(command=command):
                self.git(*command, '--allow-empty', '-m', '# subject', '-m', 'fixup! base')
                self.assertEqual(self.git('log', '-1', '--format=%s').stdout.strip(), '# subject')
                row = self.rows()[-1]
                self.assertEqual((row['verdict'], row['reason']), ('unknown', 'cleanup'))

    def test_message_source_and_edit_flags_choose_whether_to_strip_comments(self):
        self.commit('-m', 'base')
        base = self.git('rev-parse', 'HEAD').stdout.strip()
        self.git('branch', 'amend', base)
        self.install()
        template = self.root / 'template'
        template.write_text('template\n')
        visited = self.root / 'editor-ran'
        self.env['GIT_EDITOR'] = self.script(self.root / 'editor', f': > {shlex.quote(str(visited))}')
        message = shlex.quote('# comment\n\nfixup! replacement\n')
        self.script(self.hooks / 'prepare-commit-msg', f'printf %s {message} > "$1"')
        for args, editor in (
            ((), True), (('-am', 'subject'), False), (('-F', str(template)), False),
            (('-m', '--cleanup=strip'), False), (('--message=--cleanup=strip',), False),
            (('-C', base), False), (('-c', base), True), (('--no-edit',), False),
            (('--fixup=' + base,), False), (('--fixup=amend',), False), (('--fixup=amend:' + base,), True),
            (('--fixup=reword:' + base,), True), (('--squash=' + base,), True),
            (('-t', str(template)), True), (('-m', 'subject', '--edit'), True),
            (('-F', str(template), '-e'), True), (('-C', base, '-e'), True),
            (('--fixup=' + base, '-e'), True), (('-e', '--no-edit'), False),
        ):
            with self.subTest(args=args):
                visited.unlink(missing_ok=True)
                self.commit('--no-verbose', '--cleanup=default', *args)
                self.assertEqual(visited.exists(), editor)
                self.assertEqual(self.git('log', '-1', '--format=%s').stdout.strip(),
                                 'fixup! replacement' if editor else '# comment')
                row = self.rows()[-1]
                self.assertEqual((row['verdict'], row['reason']), ('unknown', 'cleanup'))

    def test_edited_fixup_subject_follows_blank_lines_and_comments(self):
        self.commit('-m', 'base')
        self.mode('enforce')
        self.install()
        for prefix, subject in (('   \\n\\n', 'fixup! base'), ('# editor comment\\n\\t\\n', 'squash! base')):
            with self.subTest(subject=subject):
                self.env['GIT_EDITOR'] = self.script(self.root / 'fixup-editor',
                                                     f'printf "{prefix}%s\\n" {shlex.quote(subject)} > "$1"')
                self.commit('--fixup=HEAD', '-e', '--no-verbose', '--cleanup=default')
                self.assertEqual(self.git('log', '-1', '--format=%s').stdout.strip(), subject)
        self.assertEqual([(row['verdict'], row['reason']) for row in self.rows()],
                         [('skip', 'fixup'), ('unknown', 'cleanup')])

    def test_unambiguous_non_default_comment_configs_and_large_messages(self):
        self.mode('enforce')
        self.install()
        for key, value in (('core.commentChar', ';'), ('core.commentString', '//'), ('core.commentChar', 'auto')):
            with self.subTest(key=key, value=value):
                self.git('config', key, value)
                self.assertNotEqual(self.commit('-m', 'no stamp', check=False).returncode, 0)
                self.git('config', '--unset', key)
        message = self.root / 'large-message'
        message.write_text('x' * 1_000_001 + '\n')
        self.commit('-F', str(message))
        self.git('config', 'core.commentChar', '#')
        self.commit('-m', 'default comment', '-m', STAMP)
        self.assertEqual([(row['verdict'], row['reason']) for row in self.rows()],
                         [('block', 'no-line')] * 3 + [('unknown', 'size'), ('pass', '')])


if __name__ == '__main__':
    unittest.main()

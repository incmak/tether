"""The visible Claude frame must prove which keys a card can send."""
import unittest_isolated  # noqa: F401

from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

import permissions_dialog
import terminal_input as terminal
from test_needs import BASH as OLD_BASH, PLAN as OLD_PLAN


FIXTURES = Path(__file__).with_name('fixtures')
SCREEN_KEYS = 'claude_2.1.337_screen_keys'
ENTRY = {'id': '%337', 'agent': 'claude', 'thread': 'parser-fixture'}
MOVEMENT = ['Up', 'Down', 'Enter']


def frame(name, folder=SCREEN_KEYS):
    return (FIXTURES / folder / name).read_text()


def approval(frame):
    return terminal.approval(terminal.prompt_actions.plain(frame), True)


class ClaudeApprovalKeysTests(unittest.TestCase):
    def check_capture(self, plain, styled, keys):
        cards = [approval(screen) for screen in (plain, styled)]
        for card in cards:
            self.assertEqual(terminal.approval_keys(card), keys)
        self.assertEqual(cards[0]['id'], cards[1]['id'])
        self.assertEqual(cards[0]['options'], cards[1]['options'])

    def test_337_wide_wrapped_scrollback_and_curly_labels(self):
        choices = {
            'approval-bash-120': (4, 'touch probe-1'),
            'approval-bash-60': (4, 'touch probe-1'),
            'approval-bash-down': (4, 'touch probe-1'),
            'approval-bash-rule': (4, 'npm --version'),
            'approval-edit': (3, 'sample.txt'),
            'approval-read-outside': (3, 'Read(/etc/hostname)'),
            'approval-write': (3, 'notes.txt'),
            'trust': (2, '/workspace/probe-00/work'),
        }
        for name, (count, request) in choices.items():
            with self.subTest(name=name):
                plain = frame(name + '.txt')
                self.check_capture(plain, frame(name + '.ansi'), MOVEMENT + ['Escape'])
                card = approval(plain)
                self.assertEqual(len(card['options']), count)
                self.assertIn(request, card['text'])
                self.assertNotIn('Confirm tool use', card['text'])
        trust = approval(frame('trust.txt'))
        self.assertEqual(trust['options'][trust['_selected']]['text'], 'No, exit')

    def test_337_fifty_columns_keeps_capture_id_and_keys(self):
        folder = 'claude_2.1.337_approval_narrow'
        self.check_capture(frame('permission_50_plain.txt', folder), frame('permission_50_styled_plain.txt', folder),
                           MOVEMENT + ['Escape'])

    def test_live_60_column_approvals_prove_keys_in_both_capture_formats(self):
        for name in ('bash-python', 'bash-curl', 'bash-npm', 'read-outside', 'read-outside2', 'write-outside'):
            with self.subTest(name=name):
                folder = 'claude_2.1.332_approvals'
                plain, styled = frame(name + '.txt', folder), frame(name + '.ansi', folder)
                self.check_capture(plain, styled, MOVEMENT + ['Escape'])
                kind, binding = terminal.screen_key_prompt(ENTRY, plain)
                self.assertEqual((kind, binding['screenKeys']), ('approval', MOVEMENT + ['Escape']))
                self.assertEqual(terminal.screen_key_prompt(ENTRY, styled), (kind, binding))

    def test_337_plan_allows_feedback_row_without_a_no_or_escape_hint(self):
        self.check_capture(frame('plan-approval.txt'), frame('plan-approval.ansi'), MOVEMENT)
        card = approval(frame('plan-approval.txt'))
        self.assertEqual([option['text'] for option in card['options']], [
            'Yes, and use auto mode', 'Yes, manually approve edits', 'Tell Claude what to change',
        ])
        self.assertIn('Plan: add "# sample" header', card['text'])
        self.assertIsNone(card['_reject'])

    def test_approval_requires_visible_request_between_title_and_question(self):
        for name, title in (('approval-bash-120', ' Bash command'), ('approval-edit', ' Edit file')):
            with self.subTest(name=name):
                plain = frame(name + '.txt')
                lines = plain.splitlines()
                begin = lines.index(title)
                end = next(i for i, line in enumerate(lines[begin + 1:], begin + 1) if line.lstrip().startswith('Do you want'))
                clipped = '\n'.join(lines[:begin + 1] + lines[end:])
                self.assertTrue(approval(plain)['actionable'])
                self.assertFalse(approval(clipped)['actionable'])
                self.assertEqual(terminal.approval_keys(approval(clipped)), [])

    def test_approval_refuses_non_choice_between_options(self):
        for new_row in ('   Foreign body row\n', '   ────────────────────\n', '\n'):
            for name in ('approval-bash-120', 'approval-edit'):
                with self.subTest(new_row=new_row, name=name):
                    plain = frame(name + '.txt')
                    changed = plain.replace('   2. Yes,', new_row + '   2. Yes,', 1)
                    self.assertNotEqual(plain, changed)
                    self.assertFalse(approval(changed)['actionable'])
        for name in ('approval-bash-rule', 'approval-read-outside'):
            with self.subTest(aligned=name):
                plain = frame(name + '.txt')
                changed = plain.replace('   3.', '      This fits on the preceding row.\n   3.', 1)
                self.assertNotEqual(plain, changed)
                self.assertFalse(approval(changed)['actionable'])

    def test_approval_escape_requires_only_recognized_hint_tokens(self):
        plain = frame('approval-bash-120.txt')
        for token in ('ctrl+x z to inspect', 'Esc to inspect'):
            with self.subTest(token=token):
                changed = plain.replace('ctrl+x r to report unwanted prompt', token)
                self.assertEqual(terminal.approval_keys(approval(changed)), MOVEMENT)

    def test_named_session_closing_rule_is_part_of_the_dialog(self):
        # Live 2.1.337: a named session draws its name in the rule under the footer.
        for name in ('approval-edit-named-session.txt', 'approval-edit-named-session.ansi'):
            with self.subTest(name=name):
                card = approval(frame(name))
                self.assertTrue(card['actionable'])
                self.assertEqual(terminal.approval_keys(card), [*MOVEMENT, 'Escape'])
        plain = frame('approval-bash-120.txt').rstrip('\n')
        named = plain + '\n' + '─' * 90 + ' some-task ─\n'
        self.assertEqual(terminal.approval_keys(approval(named)), [*MOVEMENT, 'Escape'])
        later = named + 'A newer plain screen row\n'
        self.assertFalse(approval(later)['actionable'])

    def test_approval_does_not_offer_keys_after_a_newer_plain_row(self):
        for name in ('approval-bash-120.txt', 'approval-edit.txt'):
            with self.subTest(name=name):
                card = approval(frame(name) + '\nA newer plain screen row\n')
                self.assertFalse(card['actionable'])
                self.assertEqual(terminal.approval_keys(card), [])

    def test_approval_label_families_refuse_unrecognized_prefixes(self):
        folder = 'claude_2.1.332_approvals'
        bash = frame('bash-python.txt', folder)
        write = frame('write-outside.txt', folder)
        trust = frame('trust.txt')
        access = terminal.prompt_actions.plain(frame('bash-40.ansi', 'claude_2.1.332_narrow_menus'))
        explain = bash.replace('4. No', '4. No, explain what must change before retrying')
        mutations = (
            (bash, '1. Yes', '1. Yes please inspect'),
            (bash, '1. Yes', '1. Maybe'),
            (bash, '1. Yes', '1. Yes, inspect first'),
            (bash, '2. Yes, and don’t ask again for:', '2. Yes, and don’t ask later for:'),
            (bash, '2. Yes, and don’t ask again for: python3 *', '2. Yes, and don’t ask again for:'),
            (bash, '3. Yes, and switch to auto mode', '3. Yes, and switch to any mode'),
            (bash, '2. Yes, and don’t ask again for: python3 *', '2. Yes, and don’t ask again for: python3 …'),
            (bash, '· auto mode handles', '· auto mode inspects'),
            (write, 'common file commands', 'all file commands'),
            (write, '(shift+tab)', '(shift+x)'),
            (frame('read-outside.txt', folder), 'Yes, allow reading from', 'Yes, allow writing to'),
            (write, 'Yes, and switch to accept edits', 'Yes, and switch to reject edits'),
            (access, 'Yes, and always allow access to', 'Yes, and always inspect access to'),
            (bash, '4. No', '4. No, inspect first'),
            (OLD_BASH, 'No, and tell Claude what to do differently', 'No, and ask Claude what to do differently'),
            (explain, 'No, explain what must change', 'No, inspect what must change'),
            (OLD_PLAN, 'Yes, and auto-accept edits', 'Yes, and auto-reject edits'),
            (OLD_PLAN, 'Yes, manually approve edits', 'Yes, manually inspect edits'),
            (OLD_PLAN, 'No, keep planning', 'No, start planning'),
            (OLD_PLAN, 'Tell Claude what to change', 'Ask Claude what to change'),
            (trust, 'Yes, I trust this folder', 'Yes, I inspect this folder'),
            (trust, 'No, exit', 'No, stay'),
        )
        for plain, old, new in mutations:
            with self.subTest(old=old, new=new):
                self.assertIn('Enter', terminal.approval_keys(approval(plain)))
                changed = plain.replace(old, new, 1)
                self.assertNotEqual(changed, plain)
                self.assertEqual(terminal.screen_key_prompt(ENTRY, changed)[1], {})

    def test_337_consent_rows_from_the_binary_give_keys(self):
        # Claude Code 2.1.337 builds these rows from fixed words around paths and command names (strings read from the
        # installed binary's consent-row factory). Each one on a real capture must keep the card answerable.
        bash = frame('approval-bash-120.txt')
        shown = '2. Yes, and always allow access to /workspace/probe-00/work from this project'
        rows = (
            "Yes, and allow Claude to edit files in this project's .claude folder for this session",
            'Yes, and allow Claude to edit files in its ~/.claude folder for this session',
            'Yes, allow reading from ~/notes from this project',
            'Yes, allow reading from src/ and docs/ during this session',
            'Yes, and allow access to /workspace/probe-00/work and git commands',
            'Yes, and allow /workspace/a and /workspace/b access and git and npm commands',
            'Yes, and always allow access to ~/work from this project',
            "Yes, and don't ask again for git commands in /workspace/probe-00/work",
        )
        for row in rows:
            with self.subTest(row=row):
                card = approval(bash.replace(shown, '2. ' + row))
                self.assertEqual(card['options'][1]['text'], row)
                self.assertEqual(terminal.approval_keys(card), MOVEMENT + ['Escape'])
        refused = (
            'Yes, and allow Claude to edit files in some folder for this session',
            'Yes, and allow /workspace/a access and git',
            'Yes, and allow access to /workspace/a',
            'Yes, allow reading from /etc for ever',
            'Yes, and allow access to /workspace/probe-00/… and git commands',
        )
        for row in refused:
            with self.subTest(refused=row):
                self.assertEqual(terminal.approval_keys(approval(bash.replace(shown, '2. ' + row))), [])
        # Live capture of the .claude folder row (2.1.337, 120 columns).
        self.check_capture(frame('approval-edit-claude-folder.txt'), frame('approval-edit-claude-folder.ansi'),
                           MOVEMENT + ['Escape'])
        trust = frame('trust.txt').replace('Yes, I trust this folder', 'Yes, I trust this folder and its repository')
        self.assertEqual(terminal.approval_keys(approval(trust)), MOVEMENT + ['Escape'])
        self.assertEqual(terminal.approval_keys(approval(trust.replace('and its repository', 'and its files'))), [])

    TRUST_353 = {
        'trust': ('Trust this repository and your home folder?', 'Yes, I trust this repository and my home folder'),
        'trust_folder': ('Trust this folder?', 'Yes, I trust this folder'),
        'trust_home': ('Trust this folder?', 'Yes, I trust this folder'),
        'trust_home_repository': (
            'Trust this repository and your home folder?', 'Yes, I trust this repository and my home folder'),
        'trust_home_repository_long': (
            'Trust this repository and your home folder?', 'Yes, I trust this repository and my home folder'),
        'trust_long_folder': ('Trust this folder?', 'Yes, I trust this folder'),
        'trust_long_repository': ('Trust this repository?', 'Yes, I trust this repository'),
        'trust_repository': ('Trust this repository?', 'Yes, I trust this repository'),
        'trust_spaces': ('Trust this folder?', 'Yes, I trust this folder'),
    }

    def test_353_trust_cards_give_keys(self):
        # B1556: the title names what Yes trusts and the path moved below it. The repository card read as a plain picker.
        folder = 'claude_2.1.353_screens'
        for name, (title, yes) in self.TRUST_353.items():
            for width in (120, 47):
                with self.subTest(name=name, width=width):
                    plain, styled = (frame(f'{name}_{width}.{kind}', folder) for kind in ('txt', 'ansi'))
                    self.check_capture(plain, styled, MOVEMENT + ['Escape'])
                    card = approval(styled)
                    self.assertTrue(card['_trust'])
                    self.assertTrue(card['text'].startswith(title))
                    self.assertEqual([option['text'] for option in card['options']], ['No, exit', yes])
                    self.assertEqual(card['options'][card['_selected']]['text'], 'No, exit')
                    self.assertEqual(card['answers'], {'approve': None, 'reject': 1})  # no one-tap Yes
                    self.assertEqual(terminal.screen_key_prompt(ENTRY, styled)[0], 'approval')

    def test_353_trust_card_with_any_other_row_is_read_only(self):
        folder = 'claude_2.1.353_screens'
        wide, narrow, home, both = (frame(name + '.txt', folder)
                              for name in ('trust_repository_120', 'trust_long_folder_47', 'trust_home_47',
                                           'trust_home_repository_47'))
        path = ' /srv/tmp/screens-abcdefgh/repo\n'
        mutations = (
            (wide, 'Yes, I trust this repository', 'Yes, I trust this folder'),
            (wide, 'Yes, I trust this repository', 'Yes, I trust this repository and my home folder'),
            (wide, 'No, exit', 'No, continue without trusting the repository'),
            (wide, 'Trust this repository?', 'Trust this repository and its submodules?'),
            (wide, path, path + ' Project settings come from /srv/other\n'),
            (wide, path, path + '\n An earlier Yes doesn’t cover it.\n'),
            (wide, path, ''),
            (wide, 'can run code', 'can change settings'),
            (wide, 'enter to confirm', 'enter to continue'),
            (wide, ' Trust this repository?', ' Claude Code\n Trust this repository?'),
            (narrow, ' │ t-wraps-here\n', ' │ t-wraps-here\n │ Project settings come from /srv/other\n'),
            (narrow, ' │ t-wraps-here\n', ' t-wraps-here\n'),
            (home, 'this session only.', 'every session.'),
            (both, ' │ Opened from\n', ' │ Opened from\n │ Opened from\n'),
            (both, ' │ Opened from\n', ' │ Opened by\n'),
            (both, ' │ /srv/tmp/screens-abcdefgh/homerepo/sub\n', ''),
            (both, '/homerepo/sub\n', '/homerepo/sub\n │ and /srv/other\n'),
        )
        for plain, old, new in mutations:
            with self.subTest(old=old, new=new):
                self.assertIn('Enter', terminal.approval_keys(approval(plain)))
                changed = plain.replace(old, new, 1)
                self.assertNotEqual(changed, plain)
                # Still an approval, so it never falls to the picker, whose Enter would answer it.
                self.assertEqual(terminal.screen_key_prompt(ENTRY, changed), ('approval', {}))

    def test_353_trust_title_decides_not_a_later_row_that_reads_as_a_question(self):
        # Review of B1556: a row below the title became the question, and the card's own checks were skipped.
        folder = 'claude_2.1.353_screens'
        wide = frame('trust_repository_120.txt', folder)
        narrow = frame('trust_long_folder_47.txt', folder)
        warning = 'Files here can run code without asking. Learn more\n'
        self.assertIn(warning, wide)
        path = re.compile(r'(?m)(?:^ │ .*\n)+')
        named = path.sub(lambda _: ' │ /srv/tmp/screens-abcdefgh/some-long-dir-to-\n │ trust-this-folder/sub\n', narrow)
        self.assertIn('Enter', terminal.approval_keys(approval(named)))  # the words are part of the path
        wrong_yes = wide.replace('Yes, I trust this repository', 'Yes, I trust this folder')
        screens = {
            'extra row after that path': named.replace('folder/sub\n', 'folder/sub\n │ Extra unknown warning row\n'),
            'title and Yes differ under that path': named.replace('Trust this folder?', 'Trust this repository?'),
        }
        for row in ('Do you trust the hooks in this folder?', 'Trust this folder only if you recognize its author.',
                    'Trust this folder?', 'Trust this repository?'):
            screens[f'{row} below'] = wide.replace(warning, f'{warning}\n {row}\n')
            screens[f'{row} below, other Yes'] = wrong_yes.replace(warning, f'{warning}\n {row}\n')
            screens[f'{row} below, new title'] = screens[f'{row} below'].replace(
                'Trust this repository?', 'Open this repository?', 1)
        for name, text in screens.items():
            with self.subTest(name=name):
                self.assertEqual(terminal.approval_keys(approval(text)), [])
                self.assertEqual(terminal.screen_key_prompt(ENTRY, text), ('approval', {}))

    def test_trust_card_keys_need_the_pane_folder(self):
        # B1566: below a full-width path row an unknown row reads as more path, and only the folder tells them apart.
        wide = frame('trust_long_folder_47.txt', 'claude_2.1.353_screens')
        full = wide.replace(' │ t-wraps-here\n', '')  # the last path row now fills the pane
        folder = ('/srv/tmp/screens-abcdefgh/a-long-folder-name-for-the-wrap/another-long-folder-name-tha')
        here, other = dict(ENTRY, cwd=folder), dict(ENTRY, cwd='/srv/tmp/screens-abcdefgh/other')
        added = full.replace('name-tha\n', 'name-tha\n │ Project settings come from /srv/other\n')
        self.assertNotEqual(added, full)
        for name, entry, screen, keyed in (('real card', here, full, True), ('extra row', here, added, False),
                                           ('other folder', other, full, False), ('no folder', ENTRY, full, False),
                                           ('subfolder of it', dict(ENTRY, cwd=folder + '/sub'), full, True)):
            with self.subTest(name):
                self.assertIn('Enter', terminal.approval_keys(approval(screen)))  # the screen alone looks fine
                self.assertEqual(bool(terminal.screen_key_prompt(entry, screen)[1]), keyed)
                self.assertEqual(terminal.bound_approval(entry, screen)['actionable'], keyed)

    def test_358_worktree_trust_card(self):
        root = '/var/tmp/b1566-nz3x8ji2'
        long = 'a long folder name with spaces that has to wrap inside the worktree'
        with mock.patch.object(terminal, '_main_repository', return_value=Path(root, 'repo')):
            for name, folder in (('worktree', 'sub'), ('worktree_long', long)):
                for width in (120, 60):
                    with self.subTest(name=name, width=width):
                        card = approval(frame(f'{name}_{width}.ansi', 'claude_2.1.358_trust'))
                        here = dict(ENTRY, cwd=f'{root}/wt/{folder}')
                        self.assertIn('Enter', terminal.pane_approval_keys(here, card))
                        self.assertEqual(terminal.pane_approval_keys(dict(ENTRY, cwd=f'{root}/wt'), card), [])

    def test_main_repository_of_a_linked_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()

            def worktree(common, name):
                private, top = common / 'worktrees' / name, root / name
                private.mkdir(parents=True)
                (top / 'sub').mkdir(parents=True)
                (common / 'HEAD').write_text('ref: refs/heads/main\n')
                (private / 'commondir').write_text('../..\n')
                (private / 'gitdir').write_text(f'{top}/.git\n')
                (top / '.git').write_text(f'gitdir: {private}\n')
                return top

            top, of_bare = worktree(root / 'repo/.git', 'wt'), worktree(root / 'bare.git', 'wt-bare')
            self.assertEqual(terminal._main_repository(top / 'sub'), root / 'repo')
            self.assertEqual(terminal._main_repository(of_bare), root / 'bare.git')
            self.assertIsNone(terminal._main_repository(root / 'repo'))
            private = root / 'repo/.git/worktrees/wt'
            for name, content in (('no prefix', f'{private}\n'), ('empty', ''), ('submodule', 'gitdir: ../repo/.git/modules/m\n'),
                                  ("another worktree's", f'gitdir: {private}\n'), ('too large', 'gitdir: ' + 'x' * 70000)):
                (root / name).mkdir()
                (root / name / '.git').write_text(content)
                (root / name / 'commondir').write_text(f'{root}/repo/.git\n')
                with self.subTest(name):
                    self.assertIsNone(terminal._main_repository(root / name))
            # One path names the folder or a parent. The repository elsewhere needs "Opened from", and only then.
            repo, here = ''.join(str(root / 'repo').split()), ''.join(str(top).split())
            entry = dict(ENTRY, cwd=f'{top}/')
            self.assertTrue(terminal.trust_folder_ok(entry, {'_trust_paths': [repo, here]}))
            self.assertFalse(terminal.trust_folder_ok(entry, {'_trust_paths': [repo]}))

    def test_358_extra_row_below_opened_from(self):
        root = '/var/tmp/b1566-nz3x8ji2'
        entry = dict(ENTRY, cwd=f'{root}/wt/a long folder name with spaces that has to wrap inside the worktree')
        screen = frame('worktree_long_60.txt', 'claude_2.1.358_trust')
        added = screen.replace(' worktree\n', ' worktree\n │ Project settings come from /srv/other\n')
        self.assertNotEqual(added, screen)
        with mock.patch.object(terminal, '_main_repository', return_value=Path(root, 'repo')):
            self.assertEqual(terminal.pane_approval_keys(entry, approval(added)), [])

    def test_353_trust_card_needs_its_rule_and_indent(self):
        folder = 'claude_2.1.353_screens'
        for name in ('trust_folder_120', 'trust_long_folder_47'):
            rows = frame(f'{name}.txt', folder).splitlines()
            title = next(i for i, row in enumerate(rows) if row.strip() == 'Trust this folder?')
            card = '\n'.join(rows[title:])
            self.assertIn('Enter', terminal.approval_keys(approval('\n'.join(rows))))
            for above in ('', '● Look at this dialog:\n\n'):
                with self.subTest(name=name, above=above):
                    self.assertEqual(terminal.approval_keys(approval(above + card)), [])
        wide = frame('trust_folder_120.txt', folder)
        changed = re.sub(r'(?m)^ (?=[/~])', '!', wide, count=1)
        self.assertNotEqual(changed, wide)
        self.assertEqual(terminal.approval_keys(approval(changed)), [])

    def test_permission_choice_requires_allow_once_first_and_reject_last(self):
        plain = OLD_BASH.replace('1. Yes', '1. Yes, allow once')
        once, rule = 'Yes, allow once', "Yes, and don't ask again for rm commands in /work"
        self.assertIn('Enter', terminal.approval_keys(approval(plain)))
        for changed in (
                plain.replace(f'1. {once}', f'1. {rule}').replace(f'2. {rule}', f'2. {once}'),
                plain.replace(f'2. {rule}', '2. No'),
                plain.replace(f'2. {rule}', '2. Yes')):
            with self.subTest(changed=changed):
                self.assertEqual(terminal.approval_keys(approval(changed)), [])


class ClaudeOtherScreenKeysTests(unittest.TestCase):
    def test_337_permissions_keys_follow_visible_hint_tokens(self):
        switch = ['Escape', 'Left', 'Right']
        states = {
            'permissions-open-120': ('Allow', switch + ['Down']),
            'permissions-open-60': ('Allow', switch + ['Down']),
            'permissions-down': ('Allow', switch + ['Up', 'Down', 'Enter']),
            'permissions-down2': ('Allow', switch + ['Up', 'Down', 'Enter']),
            'permissions-right': ('Ask', switch + ['Down', 'Enter']),
            'permissions-recently-blocked': ('Recently blocked', switch),
            'permissions-workspace': ('Workspace', switch + ['Down']),
        }
        for name, (tab, keys) in states.items():
            with self.subTest(name=name):
                styled = frame(name + '.ansi')
                dialog = permissions_dialog.parse(frame(name + '.txt'), styled)
                self.assertEqual(dialog['tab'], tab)
                self.assertEqual(terminal.permissions_keys(dialog), keys)
                self.assertEqual(terminal.screen_key_prompt(ENTRY, styled)[1]['screenKeys'], keys)
        for width in (60, 120):
            with self.subTest(width=width):
                styled = frame(f'permissions-{width}.ansi', 'claude_2.1.337_dialogs')
                self.assertEqual(terminal.screen_key_prompt(ENTRY, styled)[1]['screenKeys'], switch + ['Down'])

    def test_permissions_history_refuses_later_input_or_other_content(self):
        for name in ('permissions-open-60', 'permissions-down'):
            styled = frame(name + '.ansi')
            for tail in ('───\n❯ newer input\n───', 'A newer plain screen row'):
                with self.subTest(name=name, tail=tail):
                    current = styled + '\n' + tail
                    self.assertIsNone(permissions_dialog.parse(terminal.prompt_actions.plain(current), current))

    def test_permissions_exact_tokens_and_unique_marked_row(self):
        styled = frame('permissions-open-120.ansi')
        plain = terminal.prompt_actions.plain(styled)
        dialog = permissions_dialog.parse(plain, styled)
        for hint in ('↓ to navigate', '↓ to select'):
            with self.subTest(hint=hint):
                self.assertEqual(terminal.permissions_keys(dict(dialog, hint=hint, selected=None)), ['Down'])
        self.assertEqual(terminal.permissions_keys(dict(dialog, hint='Enter to confirm', selected=None)), ['Enter'])
        self.assertEqual(terminal.permissions_keys(dict(dialog, hint='Enter to inspect', selected=None)), [])
        self.assertEqual(terminal.permissions_keys(dict(dialog, tab='Unknown')), [])
        unfamiliar = styled.replace('Recently blocked', 'New tab').replace('↓ to navigate', 'Enter to confirm')
        self.assertEqual(terminal.screen_key_prompt(ENTRY, unfamiliar), ('permissions', {}))
        clipped = frame('permissions-open-60.ansi')
        ambiguous = clipped.replace('Add a new rule…', 'Add a new rule…\n  ❯ A second marked row')
        ambiguous_dialog = permissions_dialog.parse(terminal.prompt_actions.plain(ambiguous), ambiguous)
        self.assertIsNone(ambiguous_dialog['selected'])
        self.assertNotIn('Down', terminal.permissions_keys(ambiguous_dialog))

    def test_permissions_retry_requires_hint_and_eligible_recently_blocked_row(self):
        styled = frame('permissions-recently-blocked.ansi')
        self.assertNotIn('r', terminal.screen_key_prompt(ENTRY, styled)[1]['screenKeys'])
        blocked = styled.replace('No recent blocks. Commands auto mode blocks will appear here.',
                                 'Commands auto mode recently blocked. Approving adds no rule.\n\n  ❯ 1. ✘ Pending command')
        offered = blocked.replace('Esc to close', 'r to retry · Esc to close')
        self.assertIn('r', terminal.screen_key_prompt(ENTRY, offered)[1]['screenKeys'])
        ineligible = offered.replace('Pending command', 'Pending command\n\n  example\n  This row can’t be approved here: example')
        self.assertNotIn('r', terminal.screen_key_prompt(ENTRY, ineligible)[1]['screenKeys'])

    def test_picker_enter_hint_can_appear_after_other_tokens(self):
        for suffix in ('txt', 'ansi'):
            with self.subTest(suffix=suffix):
                styled = frame('model-picker.' + suffix)
                kind, binding = terminal.screen_key_prompt(ENTRY, styled)
                self.assertEqual(kind, 'picker')
                self.assertEqual(set(binding['screenKeys']), {'Up', 'Down', 'Enter', 'Escape', 'Left', 'Right'})
        for name, enter in (('claude_rewind_150x39.txt', 'Enter to continue'),
                            ('claude_2.1.325_external_imports_140x40.txt', 'Enter to confirm')):
            with self.subTest(name=name):
                plain = (FIXTURES.parent / 'test_fixtures' / 'pickers' / name).read_text()
                picker = terminal.claude_picker(plain)
                self.assertIn('Enter', terminal.picker_keys(picker))
                changed = plain.replace(enter, 'Enter to inspect')
                self.assertNotIn('Enter', terminal.screen_key_prompt(ENTRY, changed)[1].get('screenKeys', []))

    def test_picker_footer_must_end_the_screen(self):
        # B1319 review: a row below the footer means the picker is history. In every capture the footer is the last row.
        for name in ('claude_rewind_150x39.txt', 'claude_2.1.325_external_imports_140x40.txt',
                     'claude_2.1.325_external_imports_60x40.txt'):
            plain = (FIXTURES.parent / 'test_fixtures' / 'pickers' / name).read_text().rstrip()
            lower = plain.replace('Enter to', 'enter to').replace('Esc to', 'esc to')
            for case, screen in (('captured', plain), ('lowercase', lower)):
                with self.subTest(name=name, case=case):
                    self.assertIn('Enter', terminal.screen_key_prompt(ENTRY, screen + '\n\n')[1]['screenKeys'])
                    for row in ('  a newer plain row', 'a newer row at the margin'):
                        later = screen + '\n' + row
                        self.assertIsNone(terminal.cursor_picker(later))
                        self.assertNotIn('Enter', terminal.screen_key_prompt(ENTRY, later)[1].get('screenKeys', []))

    def test_2346_model_picker_keys_read_the_lowercase_footer(self):
        # B1319: 2.1.341 and later write "enter to save · esc to cancel" in lower case.
        for name in ('picker-120.ansi', 'back-60.ansi'):
            with self.subTest(name=name):
                styled = frame(name, 'claude_2.1.346_model_switch')
                kind, binding = terminal.screen_key_prompt(ENTRY, styled)
                self.assertEqual(kind, 'picker')
                self.assertEqual(set(binding['screenKeys']), {'Up', 'Down', 'Enter', 'Escape', 'Left', 'Right'})
                # Only case may differ: a changed or partial hint still gives no key.
                for hint, key in (('enter to', 'Enter'), ('esc to', 'Escape')):
                    changed = styled.replace(hint, hint.replace(' to', 'x to'))
                    self.assertNotEqual(changed, styled)
                    self.assertNotIn(key, terminal.screen_key_prompt(ENTRY, changed)[1].get('screenKeys', []))

    def test_337_side_question_and_non_actionable_frames(self):
        kind, binding = terminal.screen_key_prompt(ENTRY, frame('side-done.ansi'))
        self.assertEqual((kind, binding['screenKeys']), ('side', ['Escape', 'f']))
        for name, working in (('idle', False), ('idle-after', False), ('working', True), ('resume-picker', None)):
            with self.subTest(name=name):
                shown = frame(name + '.ansi')
                self.assertNotIn('Enter', terminal.screen_key_prompt(ENTRY, shown)[1].get('screenKeys', []))
                self.assertEqual(terminal.claude_screen_working(terminal.prompt_actions.plain(shown)), working)


class Claude346LowerCaseHintTests(unittest.TestCase):
    """Claude Code 2.1.346 writes key names in lower case and reorders some footers (B1485). Captured offline with a
    fake API at 120 and 47 columns."""

    FOLDER = 'claude_2.1.346_screens'
    ENTRY = {'id': '%346', 'agent': 'claude', 'thread': 'parser-fixture'}

    def read(self, name):
        def no_run(*args, **kwargs):
            raise AssertionError('the parser must not touch the terminal')
        return terminal.screen_key_prompt(self.ENTRY, frame(name, self.FOLDER), no_run)

    def test_cards_read_in_both_capture_formats(self):
        expected = {
            'bash_permission_120': ('approval', MOVEMENT + ['Escape']),
            'bash_permission_47': ('approval', MOVEMENT + ['Escape']),
            'permissions_allow_120': ('permissions', ['Escape', 'Left', 'Right', 'Down']),
            'permissions_ask_selected_120': ('permissions', ['Escape', 'Left', 'Right', 'Down', 'Enter']),
            'btw_answer_120': ('side', ['Escape', 'f']),
            'btw_answer_47': ('side', ['Escape', 'f']),
        }
        for name, (kind, keys) in expected.items():
            # The permissions tabs are told apart by colour, so only the styled capture proves the selected tab.
            for suffix in ('.ansi',) if kind == 'permissions' else ('.txt', '.ansi'):
                with self.subTest(name=name + suffix):
                    found, binding = self.read(name + suffix)
                    self.assertEqual((found, binding['screenKeys']), (kind, keys))

    def test_task_manager_is_left_to_its_own_reader(self):
        import subagent_stop
        for name in ('tasks_list_two_120', 'tasks_list_two_47', 'tasks_detail_one_120', 'tasks_detail_one_47'):
            with self.subTest(name=name):
                self.assertEqual(self.read(name + '.ansi'), (None, {}))
                self.assertTrue(subagent_stop.dialog_open(frame(name + '.txt', self.FOLDER)))
        wide = frame('tasks_list_two_120.txt', self.FOLDER)
        self.assertTrue(subagent_stop.list_navigation(wide) and subagent_stop.has_action(wide, 'Enter to view'))
        self.assertFalse(subagent_stop.detail_open(wide))
        self.assertEqual(len(subagent_stop.rows(wide)), 2)
        for name in ('tasks_detail_one_120', 'tasks_detail_one_47'):  # 47: "enter/space to" | "close" wraps
            with self.subTest(name=name):
                self.assertTrue(subagent_stop.detail_open(frame(name + '.txt', self.FOLDER)))

    def test_cut_foreign_or_reordered_unknown_footers_stay_read_only(self):
        base = frame('bash_permission_120.txt', self.FOLDER)
        self.assertIn(' tab to amend · esc to cancel', base)
        for footer in ('tab to amend · foreign', 'tab to am', 'tab to amend · esc to canc', 'tab to amend · Esc to quit'):
            with self.subTest(footer=footer):
                card = approval(base.replace('tab to amend · esc to cancel', footer))
                self.assertFalse(card['actionable'])
                self.assertEqual(terminal.approval_keys(card), [])

    def test_only_named_keys_change_case(self):
        import claude_hints
        self.assertEqual(claude_hints.earlier_case('↑/↓ to navigate · x to stop · enter to view · esc to close'),
                         '↑/↓ to navigate · x to stop · Enter to view · Esc to close')
        self.assertEqual(claude_hints.earlier_case('← to go back · enter/space to\n  close · esc to close'),
                         '← to go back · Enter/Space to\n  close · Esc to close')
        for text in ('c to copy · f to fork', 'press enter to go', 'entering to', 'escape to', 'tab amend'):
            with self.subTest(text=text):
                self.assertEqual(claude_hints.earlier_case(text), text)

    def test_sign_in_lower_case_esc_keeps_its_escape_key(self):
        from test_login_card import SIGN_IN
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return terminal.subprocess.CompletedProcess(argv, 0, SIGN_IN.replace('Esc to cancel', 'esc to cancel'), '')
        for screen in (SIGN_IN, SIGN_IN.replace('Esc to cancel', 'esc to cancel')):
            with self.subTest(lower=screen != SIGN_IN):
                kind, binding = terminal.screen_key_prompt(self.ENTRY, screen, run, login_screen=screen)
                self.assertEqual((kind, binding['screenKeys']), ('prompt', ['Escape']))

    def test_text_that_only_looks_like_a_footer_adds_no_key(self):
        """Codex review r1 of B1485: output or answer text must not pass for a 2.1.346 footer."""
        import side_question
        import subagent_stop
        detail = frame('tasks_detail_one_120.txt', self.FOLDER)
        # Output that reads "x to stop" still counts, as on every earlier version (single-letter hints never change
        # case): filed as a backlog item for footer-scoped actions in subagent_stop.
        self.assertTrue(subagent_stop.detail_open(detail))
        answer = frame('btw_answer_120.txt', self.FOLDER)
        self.assertFalse(subagent_stop.detail_open(answer.replace('Example', 'enter/space to close')))
        rows = answer.rstrip().splitlines()
        self.assertEqual(rows[-1].strip(), 'c to copy · f to fork · esc to close')
        forged = '\n'.join(rows[:-1] + ['  Press c to copy · f to fork · esc to close']) + '\n'
        self.assertIsNone(side_question.detect(forged))
        bash = frame('bash_permission_120.txt', self.FOLDER)
        cut = approval(bash.replace('tab to amend · esc to cancel', 'tab to amend'))
        self.assertEqual(terminal.approval_keys(cut), [])

    def test_prose_permissions_footer_adds_no_enter(self):
        styled = frame('permissions-recently-blocked.ansi', SCREEN_KEYS)
        plain = terminal.prompt_actions.plain(styled)
        dialog = permissions_dialog.parse(plain, styled)
        self.assertIsNotNone(dialog)
        forged = dict(dialog, hint='Press esc to close · enter to confirm')
        self.assertNotIn('Enter', terminal.permissions_keys(forged))

    def test_wrapped_47_column_detail_is_the_tasks_panel(self):
        import subagent_stop
        self.assertTrue(subagent_stop.tasks_panel_open(frame('tasks_detail_one_47.txt', self.FOLDER)))
        self.assertTrue(subagent_stop.tasks_panel_open(frame('tasks_detail_one_120.txt', self.FOLDER)))

    def test_codex_round_2_screens(self):
        import side_question
        import subagent_stop
        # 2.1.330: the bar's hints sit above a blank row, the selected agent below it.
        for name in ('agent_selected.txt', 'narrow_agent_selected.txt'):
            with self.subTest(name=name):
                bar = frame(name, 'claude_2.1.330_agent_bar')
                self.assertTrue(subagent_stop.has_action(bar, 'x to stop'))
        trust = frame('tether_tab_120.txt', 'claude_2.1.346_trust').replace('enter to confirm', 'tab to amend')
        card = approval(trust)
        self.assertFalse(card['actionable'])
        self.assertEqual(terminal.approval_keys(card), [])
        answer = frame('btw_answer_120.txt', self.FOLDER).replace(
            'c to copy · f to fork · esc to close', 'ctrl+c to copy · ctrl+f to fork · esc to close')
        side = side_question.detect(answer)
        self.assertTrue(side is None or not (side['done'] or side['fork']))

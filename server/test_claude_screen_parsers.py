"""The visible Claude frame must prove which keys a card can send."""
import unittest_isolated  # noqa: F401

from pathlib import Path
import unittest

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
        blocked = styled.replace('No recent blocks. Commands auto mode blocks will appear here.', '❯ Pending command')
        offered = blocked.replace('Esc to close', 'r to retry · Esc to close')
        self.assertIn('r', terminal.screen_key_prompt(ENTRY, offered)[1]['screenKeys'])
        ineligible = offered.replace('Pending command', 'Pending command\n  This command can’t be approved here')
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

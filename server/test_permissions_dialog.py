"""Saved Claude permissions dialogs parse without terminal access."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import unittest

import permissions_dialog
import terminal_input


FIXTURES = Path(__file__).parent / 'fixtures'
TABS = ['Recently blocked', 'Allow', 'Ask', 'Deny', 'Auto mode', 'Workspace']
HEADER = '   Permissions  ' + '   '.join(TABS)
HINT = '←/→ to switch · ↓ to select · Esc to cancel'


class PermissionsDialogTests(unittest.TestCase):
    def test_337_wraps_tabs_at_60_columns(self):
        for width in (120, 60):
            with self.subTest(width=width):
                screen = (FIXTURES / 'claude_2.1.337_dialogs' / f'permissions-{width}.ansi').read_text()
                found = permissions_dialog.parse(screen, screen)
                self.assertEqual(found['tabs'], TABS)
                self.assertEqual(found['tab'], 'Allow')
                self.assertTrue(found['lines'][1].startswith("Claude Code won't ask for these."))
                self.assertEqual(found['lines'][found['selected']], '❯ Add a new rule…')

    def test_active_tab_and_selection_can_follow_the_first_tab_row(self):
        first = '  Permissions  Recently blocked   Allow   Ask   Deny\n'
        wrapped = ' ' * 15 + 'Auto mode   Workspace\n'
        screen = first + wrapped + '\n  First\n  Second\n  ' + HINT
        styled = screen.replace('Workspace', '\x1b[7mWorkspace\x1b[27m').replace('Second', '\x1b[44mSecond\x1b[0m')
        found = permissions_dialog.parse(screen, styled)
        self.assertEqual(found['tabs'], TABS)
        self.assertEqual(found['tab'], 'Workspace')
        self.assertEqual(found['lines'], ['', 'First', 'Second'])
        self.assertEqual(found['selected'], 2)

    def test_wrap_requires_aligned_distinct_tab_names(self):
        first = '  Permissions  Recently blocked   Allow   Ask   Deny\n'
        for line in (' ' * 14 + 'Auto mode   Workspace', ' ' * 15 + 'Deny   Workspace',
                     ' ' * 15 + 'Auto mode Workspace', ' ' * 15 + 'Ordinary body text'):
            with self.subTest(line=line):
                found = permissions_dialog.parse(first + line, None)
                self.assertEqual(found['tabs'], TABS[:4])
                self.assertEqual(found['lines'], [line.strip()])

    def test_saved_dialogs(self):
        for name, tab in [('ask', 'Ask'), ('recently_blocked', 'Recently blocked')]:
            with self.subTest(name=name):
                screen = (FIXTURES / f'claude_permissions_{name}.txt').read_text()
                styled = (FIXTURES / f'claude_permissions_{name}.ansi').read_text()
                found = permissions_dialog.parse(screen, styled)
                self.assertEqual(found['tabs'], TABS)
                self.assertEqual(found['tab'], tab)
                self.assertEqual(found['hint'], HINT)
                self.assertIsNone(found['selected'])
                self.assertEqual(found['empty'], tab == 'Recently blocked')
                if tab == 'Ask':
                    self.assertEqual(found['lines'], [
                        '', 'Claude Code will always ask for confirmation before using these tools.',
                        '╭' + '─' * 68 + '╮', '│ ⌕ Search…' + ' ' * 58 + '│',
                        '╰' + '─' * 68 + '╯', '', '  1. Add a new rule…'])
                else:
                    self.assertEqual(found['lines'], [
                        '', 'No recent blocks. Commands auto mode blocks will appear here.'])

    def test_cursor_row_and_command_details(self):
        for marker in ('❯', '›'):
            with self.subTest(marker=marker):
                screen = (HEADER + '\n\n   Bash(first)\n   ' + marker + ' Bash(second)\n'
                          "   This row can't be approved here\n\n   curl x\n\n"
                          '   r to retry · Enter to approve for later · Esc to close and apply\n')
                found = permissions_dialog.parse(screen, None)
                self.assertEqual(found['selected'], 2)
                self.assertEqual(found['lines'][found['selected']], marker + ' Bash(second)')
                self.assertIn("This row can't be approved here", found['lines'])
                self.assertEqual(found['lines'][-1], 'curl x')
                self.assertTrue(found['hint'].startswith('r to retry'))

    def test_background_tab_and_row_styles(self):
        for style in ('48;5;153', '44', '104', '1;38;5;16;48;5;153'):
            with self.subTest(style=style):
                screen = HEADER + '\n   First\n   Second\n   ' + HINT
                styled = (HEADER.replace('Recently blocked', '\x1b[' + style + 'm Recently blocked \x1b[0m')
                          + '\n   First\n   \x1b[' + style + 'mSecond\x1b[0m\n   ' + HINT)
                found = permissions_dialog.parse(screen, styled)
                self.assertEqual(found['tab'], 'Recently blocked')
                self.assertEqual(found['selected'], 1)

    def test_inverse_row_but_foreground_and_blank_background_are_not_selected(self):
        screen = HEADER + '\n   First\n   Second\n   ' + HINT
        styled = (HEADER + '\n\x1b[48;5;153m   \x1b[49m\x1b[38;5;104mFirst\x1b[39m'
                  '\n   \x1b[7mSecond\x1b[27m\n   ' + HINT)
        found = permissions_dialog.parse(screen, styled)
        self.assertEqual(found['selected'], 1)
        self.assertIsNone(found['tab'])

    def test_last_dialog_optional_tabs_and_unknown_active_tab(self):
        screen = HEADER + '\n   Old body\n   ' + HINT + '\n'
        screen += '   Permissions  Allow   Ask   Deny   Workspace\n   New body\n\n'
        for styled in (None, screen):
            with self.subTest(styled=styled is not None):
                found = permissions_dialog.parse(screen, styled)
                self.assertEqual(found['tabs'], ['Allow', 'Ask', 'Deny', 'Workspace'])
                self.assertIsNone(found['tab'])
                self.assertEqual(found['lines'], ['New body'])
                self.assertEqual(found['hint'], '')
                self.assertFalse(found['empty'])

    def test_plain_screen_does_not_guess_active_tab_or_empty(self):
        screen = (FIXTURES / 'claude_permissions_recently_blocked.txt').read_text()
        found = permissions_dialog.parse(screen, None)
        self.assertIsNone(found['tab'])
        self.assertFalse(found['empty'])

    def test_list_focus_shows_the_active_tab_in_inverse(self):
        # Real capture (2.1.318): after Down, the tab row shows `ESC[1;7m Ask ESC[0m` and the row has a cursor.
        name = 'claude_permissions_ask_list'
        dialog = permissions_dialog.parse((FIXTURES / f'{name}.txt').read_text(), (FIXTURES / f'{name}.ansi').read_text())
        self.assertEqual(dialog['tab'], 'Ask')
        self.assertEqual(dialog['lines'][dialog['selected']], '❯ 1. Add a new rule…')
        self.assertIn('Enter to select', dialog['hint'])

    def test_tab_background_survives_foreground_or_bold_changes(self):
        styled = HEADER.replace('Recently blocked',
                                '\x1b[48;5;153m Recently\x1b[1;38;5;16m blocked \x1b[0m')
        found = permissions_dialog.parse(HEADER + '\n   Body', styled + '\n   Body')
        self.assertEqual(found['tab'], 'Recently blocked')

    def test_prose_is_not_a_dialog(self):
        self.assertIsNone(permissions_dialog.parse('● Permissions let you choose Allow or Ask.\n❯ ', None))


class VerifiedBodyTests(unittest.TestCase):
    """B1499: a tab row and a key hint do not prove the rows between them, so keys need a body Claude really draws."""
    CAPTURES = FIXTURES / 'claude_2.1.358_permissions'
    INTRO = '  Commands auto mode recently blocked. Approving adds no rule.\n'
    EMPTY = '  No recent blocks. Commands auto mode blocks will appear here.\n'

    def keys(self, styled):
        return terminal_input.permissions_keys(permissions_dialog.parse(permissions_dialog.SGR.sub('', styled), styled))

    def blocked(self, body):
        styled = (self.CAPTURES / 'recently-blocked-120.ansi').read_text()
        plain = [permissions_dialog.SGR.sub('', line).rstrip() for line in styled.splitlines()]
        at = plain.index(self.EMPTY.rstrip())
        lines = styled.splitlines()
        lines[at] = body.rstrip('\n')
        return '\n'.join(lines).replace('←/→ to switch', '↑/↓ to navigate · r to retry · ←/→ to switch')

    def test_real_screens_keep_their_keys(self):
        tab = ['Escape', 'Left', 'Right']
        for name, keys in (('recently-blocked-120', tab), ('recently-blocked-60', tab),
                           ('auto-mode-120', [*tab, 'Down']), ('auto-mode-60', [*tab, 'Down']),
                           ('workspace-120', [*tab, 'Down']), ('workspace-60', [*tab, 'Down']),
                           ('ask-120', [*tab, 'Up', 'Down', 'Enter']), ('allow-scrolled-60', ['Escape', 'Down', 'Enter']),
                           ('allow-search-60', ['Down'])):
            with self.subTest(name=name):
                self.assertEqual(self.keys((self.CAPTURES / f'{name}.ansi').read_text()), keys)

    def test_filled_recently_blocked_list_keeps_its_keys(self):
        row = '\n  ❯ 1. ✘ curl example.test\n       Blocked just now\n\n  curl example.test\n\n  ❯ second line of the command\n'
        selected = '\n  ❯ 1. ✘ curl example.test\n       Blocked just now\n'
        tab = ['Escape', 'Left', 'Right', 'Up', 'Down']
        for name, body, keys in (
                ('list', self.INTRO + selected, [*tab, 'r']),
                ('notice above', '  Marks cleared: terminal shrank.\n' + self.INTRO + selected[1:], [*tab, 'r']),
                ('notice of 2.1.358 wraps', '  Marked as wrong. /feedback to add\n  details. Thanks.\n' + self.INTRO + selected,
                 [*tab, 'r']),
                ('intro wraps', self.INTRO.replace(' Approving', '\n  Approving') + selected, [*tab, 'r']),
                ('intro wraps early', self.INTRO.replace(' recently', '\n  recently') + selected, [*tab, 'r']),
                ('line about closing', self.INTRO + selected.replace('✘', '✔') + '     Esc will approve 1 blocked call\n  curl x\n',
                 [*tab, 'r']),
                ('more rows', self.INTRO + selected + '    2. ✘ ls\n    ↓ 3 more blocked commands\n', [*tab, 'r']),
                # Two marked rows: nothing proves which one is selected, so r stays off, as before.
                ('command text with a cursor', self.INTRO + row, tab)):
            with self.subTest(name=name):
                self.assertEqual(self.keys(self.blocked(body)), keys)

    def test_a_typed_search_may_hide_the_add_row(self):
        styled = (self.CAPTURES / 'ask-120.ansi').read_text()
        self.assertIn('type to search', styled)
        self.assertIn('Add a new rule…', styled)
        hidden = styled.replace('Add a new rule…', 'Bash(example:*)')
        self.assertEqual(self.keys(hidden), [])
        self.assertNotEqual(self.keys(hidden.replace('type to search', 'example')), [])

    def test_unknown_rows_get_no_key(self):
        other = '  ❯ Yes, delete everything\n    No\n'
        self.assertEqual(self.keys(self.blocked(other)), [])
        self.assertEqual(self.keys(self.blocked(self.INTRO)), [], 'the intro alone, without a row')
        self.assertEqual(self.keys(self.blocked(self.INTRO + '\n' + other)), [], 'rows that are not blocked commands')
        self.assertEqual(self.keys(self.blocked(self.INTRO + '\n    1. ✘ curl x\n\n  ❯ curl y\n')), [],
                         'the only cursor is in the text of the command')
        self.assertEqual(self.keys(self.blocked('  Delete everything?\n' + self.INTRO + '\n  ❯ 1. ✘ curl x\n')), [])
        # Each line has one reading: with two, this many rows would keep the match busy for hours.
        self.assertEqual(self.keys(self.blocked(self.INTRO + '\n  ❯ 1. ✘ x\n' + '     2. ✘ y\n' * 60 + '  other\n')), [])
        started = (self.CAPTURES / 'workspace-120.ansi').read_text().replace('❯', ' ').splitlines(keepends=True)
        at = next(index for index, line in enumerate(started) if 'Started in:' in line)
        self.assertEqual(self.keys(''.join([*started[:at + 1], '    ❯ Yes, delete everything\n', *started[at + 1:]])), [])
        for name in ('auto-mode-120', 'auto-mode-60', 'workspace-120', 'workspace-60', 'ask-120'):
            styled = (self.CAPTURES / f'{name}.ansi').read_text()
            lines = styled.splitlines(keepends=True)
            plain = [permissions_dialog.SGR.sub('', line).strip() for line in lines]
            first = next(index for index, line in enumerate(plain) if line.startswith('Permissions  '))
            top = next(index for index in range(first, len(plain)) if not plain[index]) + 1
            hint = next(index for index in range(top, len(plain)) if ' to switch' in plain[index])
            with self.subTest(name=name):
                self.assertNotEqual(self.keys(styled), [])
                self.assertEqual(self.keys(''.join([*lines[:top], other, '\n', *lines[hint:]])), [])

    def test_a_dialog_without_its_rule_gets_no_key(self):
        styled = (self.CAPTURES / 'workspace-120.ansi').read_text()
        self.assertEqual(self.keys(styled.replace('▔', ' ')), [])

if __name__ == '__main__':
    unittest.main()

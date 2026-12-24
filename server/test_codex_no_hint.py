"""B1669: an idle Codex tab with a draft and no warnings leaves the hint row blank. A send accepts the status block
alone only inside Codex's exact frame, with that blank last row, the cursor in the draft's last word, and text that
opens no menu. B1672: a last word "@file" or "$skill" gets a space, and the cursor must be past it. B1674: a "/command"
gets one Enter, and only when the open menu selects that command or the command menu is closed.
Real captures: fixtures/codex_*_no_hint/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import unittest
from unittest.mock import patch

from own_time import own_time

import terminal_input
from test_codex_0177_draft import CODEX, MESSAGES as DRAFTS, Pane

VERSIONS = ('0.177.3', '0.180.0')
MESSAGES = {
    'one-row-120': 'Reply with OK.', 'one-row-60': 'Reply with OK.', 'wrapped-status-60': 'Reply with OK.',
    'two-rows-120': DRAFTS['two-rows-120'],
    'lookalike-60': 'Reply OK.\n' + '─' * 60 + '\n  probe-1 default · /tmp/wsample00',
}

# Drafts that end in a mention and the pasted space (B1672), with the real cursor: (message, cursor, cursor after Left).
# After Left the cursor touches the word, so its menu is open.
MENTIONS = {
    'mention-60': ('Reply OK about @sam', (22, 36), (21, 36)),
    'mention-fill-60': ('Reply OK @' + 'x' * 46, (2, 36), (58, 35)),
    'mention-full-60': ('Reply OK @' + 'x' * 47, (3, 36), (2, 36)),
    'mention-emoji-60': ('Reply OK about here @sam\u2764\ufe0f', (29, 36), (28, 36)),
    'mention-joined-60': ('\U0001f469\u200d\U0001f4bb check @sam', (16, 36), (15, 36)),
    'mention-wide-space-60': ('@' + 'x' * 55 + '\u3000', (4, 36), (2, 36)),
}
# Codex 0.177.3 leaves a stray cell after this emoji, so the draft does not match there.
MENTIONS_0180 = {'mention-emoji-full-60': ('Reply OK @' + 'x' * 45 + '\u26a0\ufe0f', (3, 36), (2, 36))}

COMMANDS = {
    'command-120': '/status', 'command-60': '/status', 'command-short-120': '/status',
    'command-permissions-60': '/permissions', 'command-args-120': '/rename probe name',
    'command-args-60': '/rename probe name', 'command-value-60': '/usage daily', 'command-unknown-60': '/foo bar',
}


def load(version, name):
    folder = Path(__file__).with_name('fixtures') / f'codex_{version}_no_hint'
    return (folder / f'{name}.ansi').read_text(encoding='utf-8')


def width_of(name):
    return int(name.rsplit('-', 1)[1])


def idle(version, name):
    return load(version, 'empty-120' if width_of(name) == 120 else 'wrapped-status-empty-60')


def plain(screen):
    return terminal_input.ANSI_SGR.sub('', screen).splitlines()


def rules(lines, width):
    return [index for index, row in enumerate(lines) if row == '─' * width]


def each(names=tuple(MESSAGES)):
    return [(version, name, load(version, name), width_of(name)) for version in VERSIONS for name in names]


def mentions():
    return [(*case, *MENTIONS[case[1]]) for case in each(MENTIONS)] + [
        ('0.180.0', name, load('0.180.0', name), width_of(name), *case) for name, case in MENTIONS_0180.items()]


def cursor(screen, width):
    """The (column, row) after the last character of the framed draft, where a paste leaves the cursor."""
    lines = plain(screen)
    row = rules(lines, width)[-1] - 1
    return terminal_input._terminal_columns(lines[row].rstrip()), row


class Screen(Pane):
    """A pane that also answers where the cursor is; state: alternate_on, cursor_flag, cursor_x, cursor_y."""

    def __init__(self, screen, width, typed=None, state=None):
        super().__init__(screen, width, typed)
        shown = typed or screen
        self.pastes = []
        self.state = state or ((1, 1, *cursor(shown, width)) if rules(plain(shown), width) else (1, 1, 2, 0))

    def __call__(self, command, **kwargs):
        result = super().__call__(command, **kwargs)
        if 'load-buffer' in command:
            self.pastes.append(kwargs['input'].decode())
        if any('tether-cursor=' in part for part in command):
            screen, _ = terminal_input.split_pane_width(result.stdout)
            result.stdout = f"{screen}tether-cursor={','.join(map(str, self.state))}\ntether-width={self.width}\n"
        return result


class CommandScreen(Screen):
    """Shows `after` once Enter is pressed."""

    def __init__(self, screen, width, typed, after):
        super().__init__(screen, width, typed)
        self.after = after, Screen(after, width).state

    def __call__(self, command, **kwargs):
        if command[1] == 'send-keys' and command[-1] == 'Enter':
            self.screen, self.state = self.after
        return super().__call__(command, **kwargs)


class CodexNoHintTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.now = 1000.0
        self.enterContext(own_time(terminal_input, monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds):
        self.now += max(seconds, .01)

    def refuse(self, version, name, screen, message=None, state=None):
        run = Screen(idle(version, name), width_of(name), screen, state)
        with self.assertRaises(terminal_input.DraftUnverified):
            terminal_input.submit(dict(CODEX, agent_version=version), message or MESSAGES[name], run)
        self.assertTrue(run.pasted)
        self.assertNotIn('Enter', run.keys)

    def test_each_real_draft_gets_one_enter(self):
        for version, name, screen, width in each():
            with self.subTest(version=version, name=name):
                self.assertEqual(plain(screen)[-1], '')
                run = Screen(idle(version, name), width, screen)
                terminal_input.submit(dict(CODEX, agent_version=version), MESSAGES[name], run)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_only_a_send_accepts_the_blank_row(self):
        for version, name, screen, width in each():
            with self.subTest(version=version, name=name):
                entry = dict(CODEX, agent_version=version)
                self.assertIsNone(terminal_input.codex_composer_row(plain(screen), width))
                with self.assertRaisesRegex(RuntimeError, 'cannot verify the Codex input box'):
                    terminal_input.prompt_draft(entry, Screen(screen, width))

    def test_a_typed_rule_and_status_row_are_draft_text(self):
        for version, name, screen, width in each(['lookalike-60']):
            with self.subTest(version=version, name=name):
                draft = terminal_input.prompt_draft(dict(CODEX, agent_version=version), Screen(screen, width),
                                                    _blank_hint=True)
                self.assertIn('probe-1 default · /tmp/wsample00', draft[-1])
                self.refuse(version, name, screen, 'Reply OK.')

    def test_a_status_row_without_the_frame_is_refused(self):
        # Codex 0.172.0 draws no rules, so there a typed status row looks the same as the footer.
        for version, name, screen, width in each():
            with self.subTest(version=version, name=name):
                rows = screen.split('\n')
                for index in rules(plain(screen), width):
                    rows[index] = ''
                self.refuse(version, name, '\n'.join(rows))

    def test_a_rule_that_does_not_span_the_pane_is_refused(self):
        for version, name, screen, width in each():
            with self.subTest(version=version, name=name):
                self.refuse(version, name, screen.replace('─' * width, '─' * (width - 1)))

    def test_an_unknown_last_row_is_refused(self):
        for version, name, screen, _ in each():
            with self.subTest(version=version, name=name):
                self.assertTrue(screen.endswith('\n\n'))
                self.refuse(version, name, screen[:-1] + '  ctrl+c again to quit\n')

    def test_a_footer_that_is_not_the_status_block_is_refused(self):
        for version, name, screen, _ in each(['one-row-120', 'one-row-60']):
            with self.subTest(version=version, name=name):
                status = screen.split('\n')[-3]
                self.assertIn('probe-1', status)
                for other in ('  ctrl+c again to quit', status + '\n', status.replace('  ', '', 1)):
                    self.refuse(version, name, screen.replace(status, other))

    def test_an_open_menu_is_refused(self):
        for version, name, screen, _ in each(['menu-120']):
            with self.subTest(version=version, name=name):
                self.refuse(version, name, screen, 'Reply OK about @sam')
        for version, name, screen, width in each(['one-row-120']):
            with self.subTest(version=version, menu='of a kind that Tether does not know'):
                rows = screen.split('\n')
                rows[rules(plain(screen), width)[0] - 1] = '  a menu row'
                self.refuse(version, name, '\n'.join(rows))

    def test_a_menu_that_the_pane_hides_is_refused(self):
        for version, name, screen, _ in each(['hidden-menu-120']):
            with self.subTest(version=version):
                self.assertFalse(any('sample' in row for row in plain(screen)[:-3]))
                self.refuse(version, name, screen, 'L1\nL2\nL3\n@sam')

    def test_the_text_that_can_open_a_menu(self):
        for message in ('/stat', '/rename a b', ' /review @a'):
            self.assertEqual(terminal_input.codex_menu_text(message), 'command', message)
        for message in ('about @', 'a\n$demo', 'about @sam ', '@sam', '/tmp/a.png @sam'):
            self.assertEqual(terminal_input.codex_menu_text(message), 'mention', message)
        for message in ('Reply OK.', 'Ask @sam and $demo now', 'mail a@b.c', 'server/a.py', '', '/tmp/a.png', '/tmp/a.png what is this'):
            self.assertFalse(terminal_input.codex_menu_text(message), message)

    def test_a_last_mention_gets_a_space_and_one_enter(self):
        for version, name, screen, width, message, at, _ in mentions():
            for sent in (message, message + ' '):
                with self.subTest(version=version, name=name, sent=sent[-2:]):
                    run = Screen(load(version, 'wrapped-status-empty-60'), width, screen, (1, 1, *at))
                    terminal_input.submit(dict(CODEX, agent_version=version), sent, run)
                    self.assertEqual(run.pastes, [sent if sent[-1].isspace() else sent + ' '])
                    self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_cursor_that_touches_the_last_mention_is_refused(self):
        for version, name, screen, _, message, at, left in mentions():
            for column, row in (left, (at[0], at[1] - 1), (0, at[1])):
                with self.subTest(version=version, name=name, column=column, row=row):
                    self.refuse(version, name, screen, message, (1, 1, column, row))

    def test_only_a_mention_gets_a_space(self):
        for message, pasted in (('about @sam', 'about @sam '), ('a\n$demo', 'a\n$demo '), ('@', '@ '),
                                ('about @sam ', 'about @sam '), ('about @sam\n', 'about @sam\n'),
                                ('/stat', '/stat'), ('/review @a', '/review @a'), ('Ask @sam now', 'Ask @sam now'),
                                ('Reply OK.', 'Reply OK.'), ('', '')):
            self.assertEqual(terminal_input.codex_paste_text(message), pasted)

    def test_an_unchecked_version_gets_the_message_without_the_space(self):
        _, name, screen, width = each(['one-row-120'])[0]
        run = Screen(idle('0.180.0', name), width, screen.replace('Reply with OK.', 'It costs $5'))
        with self.assertRaises(terminal_input.DraftUnverified):
            terminal_input.submit(dict(CODEX, agent_version='0.181.0'), 'It costs $5', run)
        self.assertEqual(run.pastes, ['It costs $5'])
        self.assertNotIn('Enter', run.keys)

    def test_a_long_paste_label_needs_no_space_after_it(self):
        for version, name, screen, width in each(['one-row-120']):
            message = 'word ' * 239 + '@sam'
            for label, sent in (('[Pasted Content 1200 chars]', True), ('[Pasted Content 1199 chars]', False)):
                with self.subTest(version=version, label=label):
                    shown = screen.replace('Reply with OK.', label)
                    if not sent:
                        self.refuse(version, name, shown, message)
                        continue
                    run = Screen(idle(version, name), width, shown)
                    with patch.object(terminal_input, '_confirm_transcript', return_value=None):
                        terminal_input.submit(dict(CODEX, agent_version=version), message, run)
                    self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def command(self, version, name, after):
        run = CommandScreen(idle(version, name), width_of(name), load(version, name), after)
        return run, lambda: terminal_input.submit(dict(CODEX, agent_version=version), COMMANDS[name], run)

    def test_a_command_gets_one_enter(self):
        for version, name, _, _ in each(COMMANDS):
            with self.subTest(version=version, name=name):
                run, send = self.command(version, name, idle(version, name))
                send()
                self.assertEqual(run.pastes, [COMMANDS[name]])
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_command_that_opens_a_panel_is_sent(self):
        for version in VERSIONS:
            for name, panel in (('command-120', 'command-panel-120'), ('command-60', 'command-panel-60'),
                                ('command-permissions-60', 'command-permissions-panel-60')):
                with self.subTest(version=version, name=name):
                    run, send = self.command(version, name, load(version, panel))
                    send()
                    self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_an_unknown_command_gets_one_enter_and_a_clear_error(self):
        for version in VERSIONS:
            with self.subTest(version=version):
                run, send = self.command(version, 'command-unknown-60', load(version, 'command-unknown-after-60'))
                with self.assertRaisesRegex(terminal_input.DraftError, 'does not know the command /foo'):
                    send()
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_command_that_stays_in_the_box_gets_no_second_enter(self):
        for version in VERSIONS:
            with self.subTest(version=version):
                run, send = self.command(version, 'command-60', load(version, 'command-60'))
                with self.assertRaises(terminal_input.DeliveryUncertain):
                    send()
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_menu_that_selects_another_command_is_refused(self):
        for version, name, screen, _ in each(['command-prefix-120', 'command-prefix-60']):
            with self.subTest(version=version, name=name):
                self.refuse(version, name, screen, '/stat')
        for version, name, screen, width in each(['command-120', 'command-60']):
            rows = screen.split('\n')
            first = next(index for index, row in enumerate(plain(screen)) if row.startswith('› /status '))
            top = rules(plain(screen), width)[0]
            for label, changed in (
                    ('no menu', rows[:first] + [''] * (top - first) + rows[top:]),
                    ('no selected style', [*rows[:first], plain(screen)[first], *rows[first + 1:]]),
                    ('a row that is not a menu row', [*rows[:top - 1], 'text', *rows[top:]])):
                with self.subTest(version=version, name=name, label=label):
                    self.refuse(version, name, '\n'.join(changed), '/status')

    def test_arguments_with_the_command_menu_still_open_are_refused(self):
        for version, name, screen, width in each(['command-args-60']):
            with self.subTest(version=version):
                rows = screen.split('\n')
                rows[rules(plain(screen), width)[0] - 1] = '\x1b[1;7m› /rename  rename the current thread\x1b[0m'
                self.refuse(version, name, '\n'.join(rows), COMMANDS[name])

    def test_a_cursor_that_does_not_prove_the_box_is_refused(self):
        for version, name, screen, _ in each(['one-row-120']):
            column, row = cursor(screen, 120)
            for state in ((0, 1, column, row),      # Not the alternate screen: rows may follow the hint row.
                          (1, 0, column, row),      # No cursor: another part of Codex has the focus.
                          (1, 1, column, row - 1), (1, 1, column, row + 1),
                          (1, 1, 8, row)):          # Moved back into an earlier word, which could be "@sam".
                with self.subTest(version=version, state=state):
                    self.refuse(version, name, screen, state=state)

    def test_history_search_is_refused(self):
        for version, name, screen, _ in each(['inline-search-120']):
            with self.subTest(version=version):
                self.assertIn('  reverse-i-search: ', plain(screen))
                one_blank = screen.rstrip('\n') + '\n\n'
                for shown in (screen, one_blank):
                    self.refuse(version, name, shown, 'Reply with OK.', state=(0, 1, *cursor(shown, 120)))

    def test_a_disabled_or_empty_box_is_refused(self):
        for version, name, screen, _ in each(['one-row-120']):
            with self.subTest(version=version):
                marker = '\x1b[1m\x1b[39m›\x1b[0m '
                self.assertIn(marker, screen)
                self.refuse(version, name, screen.replace(marker, '\x1b[2m›\x1b[0m '))
                for text in ('', '\x1b[2mInput disabled.\x1b[0m'):
                    empty = screen.replace(marker + 'Reply with OK.', marker + text)
                    with self.assertRaisesRegex(RuntimeError, 'cannot verify the Codex input box'):
                        terminal_input.prompt_draft(dict(CODEX, agent_version=version), Screen(empty, 120),
                                                    _blank_hint=True)


if __name__ == '__main__':
    unittest.main()

"""B1669: an idle Codex tab with a draft and no warnings leaves the hint row blank. A send accepts the status block
alone only inside Codex's exact frame, with that blank last row, the cursor in the draft's last word, and text that
opens no menu. B1672: a last word "@file" or "$skill" gets a space, and the cursor must be past it. B1674: a "/command"
gets one Enter, and only when the open menu selects that command or the command menu is closed. B1675: with a picture
attached there is no hint row, so the last rows must be the status rows of the empty box. Text and pictures are pasted one part at a time.
B1681: when Codex can read the terminal background it fills the box and draws no rules.
B1685: a draft that fills the most rows Codex allows leaves one footer row or none.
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
    'command-120': '/status', 'command-60': '/status', 'command-40': '/status', 'command-short-120': '/status',
    'command-permissions-60': '/permissions', 'command-args-120': '/rename probe name',
    'command-args-60': '/rename probe name', 'command-value-60': '/usage daily', 'command-unknown-60': '/foo bar',
    'command-values-120': '/raw on', 'command-values-60': '/raw on',
}

PICTURE, PICTURE_2 = (str(terminal_input.uploads.ROOT / f'0000000{number}-image.png') for number in (1, 2))
# Drafts with pictures and text (B1675): (message, the box after each paste before the last one, the last paste).
PICTURES = {
    'picture-text-120': (f'See {PICTURE} and tell me OK', ('See', 'See [Image #1]'), 'and tell me OK'),
    'picture-text-60': (f'See {PICTURE} and tell me OK', ('See', 'See [Image #1]'), 'and tell me OK'),
    'picture-warning-60': (f'See {PICTURE} and tell me OK', ('See', 'See [Image #1]'), 'and tell me OK'),
    'picture-word-wrap-60': (f'See {PICTURE} and tell @sam', ('See', 'See [Image #1]'), 'and tell @sam '),
    'picture-mention-60': (f'See {PICTURE} and tell @sam', ('See', 'See [Image #1]'), 'and tell @sam '),
    'picture-status-60': (f'See {PICTURE} and tell @sam', ('See', 'See [Image #1]'), 'and tell @sam '),
    'picture-lines-60': (f'{PICTURE} {PICTURE_2}\nLine two\n\nLine four', ('[Image #1]', '[Image #1] [Image #2]'),
                         '\nLine two\n\nLine four'),
    'picture-long-120': (f'{PICTURE} ' + 'word ' * 239 + 'done.', ('[Image #1]',), 'word ' * 239 + 'done.'),
}

# Drafts in the filled box (B1681).
FILLED = {
    **{f'fill-one-row-{width}': 'Reply with OK.' for width in (120, 60, 40)},
    **{f'fill-two-rows-{width}': DRAFTS['two-rows-120'] for width in (120, 60, 40)},
    'fill-256-60': 'Reply with OK.',
    'fill-lines-60': 'First line.\n\n  indented second line that is short\nlast line',
    'fill-lookalike-60': MESSAGES['lookalike-60'],
}
FILLED_COMMANDS = {f'fill-command-args-{width}': '/rename probe name' for width in (120, 60, 40)}
FILL = '\x1b[48;2;44;48;51m'


def numbered(word, count):
    return '\n'.join([*(f'{word} {number}' for number in range(1, count + 1)), 'Reply OK'])


# Drafts as tall as Codex allows (B1685): (message, the empty box before it, the real cursor).
TALL = {
    'squeezed-60': (numbered('row', 4), 'squeezed-empty-60', (10, 5)),
    'fill-squeezed-60': (numbered('row', 4), 'fill-squeezed-empty-60', (10, 5)),
    'fill-full-60': (numbered('row', 5), 'fill-squeezed-empty-60', (10, 6)),
    'fill-tall-60': (numbered('line', 45), 'fill-empty-60', (10, 38)),
}

# A pane so short, or a draft so tall, that the status takes both footer rows down to the last one (B1728). In
# `short-status` the empty box cut its one status row. In `tall-status` it showed both, and in
# `capped-status` three.
TWO_ROW_STATUS = {'short-status-60': numbered('row', 1), 'tall-status-60': numbered('row', 21),
                  'capped-status-60': numbered('row', 21)}

# The empty box before each 60-column draft with a picture: its status rows must be the same.
IDLE_60 = {name: 'picture-empty-60' for name in [*PICTURES, 'picture-wrap-60'] if name.endswith('-60')}
IDLE_60.update({'picture-status-60': 'picture-status-empty-60', 'picture-warning-60': 'picture-status-empty-60',
                'picture-word-wrap-60': 'picture-word-wrap-empty-60'})


def load(version, name):
    folder = Path(__file__).with_name('fixtures') / f'codex_{version}_no_hint'
    return (folder / f'{name}.ansi').read_text(encoding='utf-8')


def width_of(name):
    return int(name.rsplit('-', 1)[1])


def idle(version, name):
    if name in TWO_ROW_STATUS:
        return load(version, name.replace('-60', '-empty-60'))
    if name in TALL:
        return load(version, TALL[name][1])
    if name.startswith('fill-'):
        return load(version, f'fill-empty-{width_of(name)}')
    if name in IDLE_60:
        return load(version, IDLE_60[name])
    return load(version, {120: 'empty-120', 40: 'empty-40'}.get(width_of(name), 'wrapped-status-empty-60'))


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
    """The (column, row) after the last character of the draft, where a paste leaves the cursor."""
    lines = plain(screen)
    if found := rules(lines, width):
        row = found[-1] - 1
    else:  # A filled box: the draft, a blank row, the status row.
        row = max((index for index, line in enumerate(lines) if line.startswith('  probe-1 default')), default=2) - 2
    return terminal_input._terminal_columns(lines[row].rstrip()), row


class Screen(Pane):
    """A pane that also answers where the cursor is; state: alternate_on, cursor_flag, cursor_x, cursor_y."""

    def __init__(self, screen, width, typed=None, state=None):
        super().__init__(screen, width, typed)
        shown = typed or screen
        self.pastes = []
        self.state = state or (1, 1, *cursor(shown, width))

    def __call__(self, command, **kwargs):
        result = super().__call__(command, **kwargs)
        if 'load-buffer' in command:
            self.pastes.append(kwargs['input'].decode())
        if any('tether-cursor=' in part for part in command):
            screen, _ = terminal_input.split_pane_width(result.stdout)
            result.stdout = f"{screen}tether-cursor={','.join(map(str, self.state))}\ntether-width={self.width}\n"
        return result


class PictureScreen(Screen):
    """Shows boxes[n] after paste n + 1. A box is a screen, or the text of a one-row draft in the last screen."""

    def __init__(self, screen, width, boxes, state=None):
        super().__init__(screen, width, boxes[-1], state)
        self.typed, self.last, self.count = None, self.state, 0
        self.boxes = [self.one_row(boxes[-1], box) for box in boxes[:-1]] + [boxes[-1]]

    def one_row(self, screen, text):
        rows = screen.split('\n')
        top, end = rules(plain(screen), self.width)[-2:]
        hint = [] if '[Image' in text or 'warning' in screen else ['']  # The blank hint row of a draft without a picture.
        return '\n'.join([''] * (end - top - 2) + rows[len(hint):top + 1] + ['\x1b[1m\x1b[39m›\x1b[0m ' + text]
                         + rows[end:] + hint)

    def __call__(self, command, **kwargs):
        if command[1] == 'paste-buffer':
            result = super().__call__(command, **kwargs)
            self.typed = self.boxes[min(self.count, len(self.boxes) - 1)]
            self.count += 1
            self.state = self.last if self.count >= len(self.boxes) else (1, 1, *cursor(self.typed, self.width))
            return result
        result = super().__call__(command, **kwargs)
        if command[1] == 'show-options':
            result.stdout = '1\n'  # The last key in this pane: long ago.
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
        self.now, self.step = 1000.0, .01
        self.enterContext(own_time(terminal_input, monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds):
        self.now += max(seconds, self.step)

    def refuse(self, version, name, screen, message=None, state=None):
        run = Screen(idle(version, name), width_of(name), screen, state)
        with self.assertRaises(terminal_input.DraftUnverified):
            terminal_input.submit(dict(CODEX, agent_version=version), message or MESSAGES[name], run)
        self.assertTrue(run.pasted)
        self.assertNotIn('Enter', run.keys)

    def test_a_status_on_both_footer_rows_gets_one_enter(self):
        for version, name, screen, width in each(TWO_ROW_STATUS):
            with self.subTest(version=version, name=name):
                self.assertNotEqual(plain(screen)[-1], '')
                run = Screen(idle(version, name), width, screen)
                terminal_input.submit(dict(CODEX, agent_version=version), TWO_ROW_STATUS[name], run)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_hint_on_the_last_footer_row_is_refused(self):
        for version, name, screen, _ in each(TWO_ROW_STATUS):
            rows = screen.rstrip('\n').split('\n')
            cut = plain(load(version, 'short-status-empty-60'))[-2]
            self.assertTrue(cut.endswith('…'))
            for hint in ('  Paste pending.', '  ctrl+c again to quit', '  reverse-i-search: '):
                for label, status in (('cut', cut), ('whole first row', rows[-2])):
                    with self.subTest(version=version, name=name, hint=hint, status=label):
                        self.refuse(version, name, '\n'.join([*rows[:-2], status, hint, '']), TWO_ROW_STATUS[name])
            if name == 'short-status-60':  # A pane that grew after the empty box has room for a hint under two rows.
                for hint in ('  Paste pending.', '  ctrl+c again to quit', '  tab to queue message'):
                    with self.subTest(version=version, name=name, hint=hint, status='both rows'):
                        self.refuse(version, name, '\n'.join([*rows, hint, '']), TWO_ROW_STATUS[name])
            with self.subTest(version=version, name=name, status='changed'):
                self.refuse(version, name, screen.replace('probe-1 default', 'probe-2 default'), TWO_ROW_STATUS[name])

    def test_two_footer_rows_need_the_status_of_the_empty_box(self):
        whole, cut = ['  a · b · c · d'], ['  a · b · c…']
        for label, below, idle_status, accepted in (
                ('past the cut', ['  a · b ·', '  c · d'], cut, True),
                ('cut inside a word', ['  a · bb', 'bbbbbb · d'], ['  a · bbbbb…'], True),
                ('the first row holds all the cut showed', ['  a · b · c', 'ontinued'], cut, False),
                ('not past the cut', ['  a · b · c · d', '  Paste pending.'], cut, False),
                ('another text', ['  a · b ·', '  Paste pending.'], cut, False),
                ('the empty box showed it all', ['  a · b · c · d', '  Paste pending.'], whole, False),
                ('the two rows of the empty box', ['  a · b ·', '  c · d'], ['  a · b ·', '  c · d'], True),
                ('one of its two rows changed', ['  a · b ·', '  Paste pending.'], ['  a · b ·', '  c · d'], False),
                ('a hint row under the two', ['  a · b ·', '  c · d', '  Paste pending.'], cut, False),
                ('two of three rows', ['  a · b ·', '  c…'], ['  a · b ·', '  c · d ·', '  e'], True),
                ('three of four rows', ['  a ·', '  b ·', '  c…'], ['  a ·', '  b ·', '  c · d ·', '  e'], True),
                ('two of three, second not cut', ['  a · b ·', '  c'], ['  a · b ·', '  c · d ·', '  e'], False),
                ('two of three, another cut', ['  a · b ·', '  x…'], ['  a · b ·', '  c · d ·', '  e'], False),
                ('two of three, only the mark', ['  a · b ·', '  …'], ['  a · b ·', '  c · d ·', '  e'], False),
                ('two of three, first changed', ['  a · x ·', '  c…'], ['  a · b ·', '  c · d ·', '  e'], False),
                ('blank last row', ['  a · b ·', ''], cut, False), ('one row', ['  a · b · c · d'], cut, False),
                ('no empty box', ['  a · b ·', '  c · d'], None, False)):
            with self.subTest(label):
                self.assertEqual(terminal_input._codex_status_wrapped(below, idle_status), accepted)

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
                                ('command-40', 'command-panel-40'),
                                ('command-permissions-60', 'command-permissions-panel-60')):
                with self.subTest(version=version, name=name):
                    run, send = self.command(version, name, load(version, panel))
                    send()
                    self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_the_compact_status_panel_with_a_usage_link_is_sent(self):
        run, send = self.command('0.177.3', 'command-40', load('0.177.3', 'command-panel-link-40'))
        send()
        self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_last_row_that_is_not_the_whole_compact_legend_is_not_a_panel(self):
        for version in VERSIONS:
            for name, panel in (('command-40', 'command-panel-40'), ('command-fill-40', 'fill-command-panel-40')):
                rows = load(version, panel).rstrip().split('\n')
                at = next(index for index, row in enumerate(plain('\n'.join(rows))) if row.endswith(' all  esc'))
                legend = rows[at]
                self.assertRegex(legend, terminal_input._CODEX_PANEL_LEGEND)
                key = legend[legend.index(' all  ') + len(' all  '):]  # The styled "esc" alone.
                for label, last in (
                        ('plain text', '  ←→  ↑/↓/j/k  c all  esc'),
                        ('only the bold esc', '  ' + key),
                        ('chat text that ends in a bold esc', '  To stop it, press ' + key),
                        ('text before the legend', '• ' + legend.lstrip()),
                        ('text after the legend', legend + ' to stop'),
                        ('a row cut in esc', legend.replace('esc', 'es')),
                        ('a row with no copy key', legend.replace(' all  ', '  ')),
                        ('an unknown key', legend.replace(' all  ', ' all  x more  '))):
                    with self.subTest(version=version, panel=panel, label=label):
                        self.assertNotEqual(last, legend)
                        after = '\n'.join([*rows[:at], last, ''])
                        width = width_of(name)
                        empty = load(version, f'fill-empty-{width}') if 'fill' in name else idle(version, name)
                        run = CommandScreen(empty, width, load(version, name), after)
                        with self.assertRaises(terminal_input.DeliveryUncertain):
                            terminal_input.submit(dict(CODEX, agent_version=version), '/status', run)
                        self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_the_compact_legend_under_the_filled_box_is_not_a_panel(self):
        for version, name, screen, width in each(['command-fill-40']):
            with self.subTest(version=version):
                legend = load(version, 'command-panel-40').rstrip().split('\n')[-1]
                self.assertRegex(legend, terminal_input._CODEX_PANEL_LEGEND)
                status = max(index for index, row in enumerate(plain(screen)) if row.startswith('  probe-1 default'))
                after = '\n'.join([*screen.split('\n')[:status], '\x1b[49m' + legend, ''])
                run = CommandScreen(load(version, f'fill-empty-{width}'), width, screen, after)
                with self.assertRaises(terminal_input.DeliveryUncertain):
                    terminal_input.submit(dict(CODEX, agent_version=version), '/status', run)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_an_unknown_command_gets_one_enter_and_a_clear_error(self):
        for version in VERSIONS:
            with self.subTest(version=version):
                run, send = self.command(version, 'command-unknown-60', load(version, 'command-unknown-after-60'))
                with self.assertRaisesRegex(terminal_input.DraftError, 'does not know the command /foo'):
                    send()
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_panel_on_the_last_row_without_a_selected_row_is_sent(self):
        for version in VERSIONS:
            with self.subTest(version=version):
                panel = load(version, 'command-permissions-panel-60')
                self.assertIn('› ', panel)
                run, send = self.command(version, 'command-permissions-60', panel.replace('› ', '  '))
                send()
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_an_uppercase_command_that_opens_its_picker_is_sent(self):
        picker = Path(__file__).with_name('fixtures') / 'codex_0.177.3_model/models-at-8-120.ansi'
        typed = load('0.177.3', 'command-120').replace('› /status ', '› /model ').replace('/status\n', '/MODEL\n')
        run = CommandScreen(idle('0.177.3', 'command-120'), 120, typed, picker.read_text(encoding='utf-8'))
        terminal_input.submit(dict(CODEX, agent_version='0.177.3'), '/MODEL', run)
        self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_an_old_unknown_command_notice_proves_nothing(self):
        def noticed(screen):
            rows = screen.split('\n')
            self.assertEqual(rows[8].strip(), '')
            return '\n'.join([*rows[:8], "• Unrecognized command '/status'.", *rows[9:]])
        for version in VERSIONS:
            with self.subTest(version=version):
                typed = noticed(load(version, 'command-60'))
                run = CommandScreen(noticed(idle(version, 'command-60')), 60, typed, typed)
                with self.assertRaises(terminal_input.DeliveryUncertain):
                    terminal_input.submit(dict(CODEX, agent_version=version), '/status', run)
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

                ends_in_choice = '\n'.join(rows).replace('probe name', '/rename')
                self.assertNotEqual(ends_in_choice, '\n'.join(rows))
                self.refuse(version, name, ends_in_choice, '/rename /rename')

    def test_arguments_in_a_box_that_fills_the_pane_need_the_cursor(self):
        lines = ['─' * 60, '› /rename probe name', '  more', '─' * 60]
        for at, ready in ((None, False), ((9, 1), False), ((10, 1), True), ((2, 2), True), ((2, 3), False)):
            with self.subTest(cursor=at):
                self.assertEqual(terminal_input._codex_menu_ready(lines, lines, 1, 3, 'arguments', at), ready)

    def test_a_selected_row_with_a_fill_is_read(self):
        for version, name, screen, _ in each(['command-fill-120', 'command-fill-60']):
            with self.subTest(version=version, name=name):
                lines, styled = plain(screen), screen.split('\n')
                row = next(index for index, line in enumerate(lines) if line.startswith('› /status '))
                top = next(index for index in range(row, len(lines)) if not lines[index].strip())
                self.assertEqual(terminal_input._codex_menu_choice(lines, styled, top), '/status')
        for style, selected in (('\x1b[1m\x1b[38;5;17m\x1b[48;5;111m', True), ('\x1b[0;1m\x1b[48;5;111m', True),
                                ('\x1b[1;7m', True), ('\x1b[1m\x1b[38;5;48m', False), ('\x1b[1m\x1b[39m', False),
                                ('\x1b[48;5;111m', False), ('', False)):
            with self.subTest(style=style):
                choice = terminal_input._codex_menu_choice(['› /status  x'], [style + '› /status  x'], 1)
                self.assertEqual(choice, '/status' if selected else None)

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

    def picture(self, version, name, last=None, state=None, message=None, **entry):
        text, boxes, pasted = PICTURES[name]
        last, width, self.step = last or load(version, name), width_of(name), .5
        column, row = cursor(last, width)
        run = PictureScreen(idle(version, name), width, [*boxes, last],
                            state or (1, 1, column + pasted.endswith(' '), row))
        return run, lambda: terminal_input.submit(dict(CODEX, agent_version=version, **entry), message or text, run)

    def refuse_picture(self, *args, **options):
        run, send = self.picture(*args, **options)
        with self.assertRaises(terminal_input.DraftUnverified):
            send()
        self.assertTrue(run.count)
        self.assertNotIn('Enter', run.keys)

    def test_each_real_draft_with_a_picture_gets_one_enter(self):
        for version, name, screen, _ in each(PICTURES):
            with self.subTest(version=version, name=name):
                self.assertNotEqual(plain(screen)[-1], '')
                run, send = self.picture(version, name)
                with patch.object(terminal_input, '_confirm_transcript', return_value=None):
                    send()
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)
                self.assertEqual(run.count, len(PICTURES[name][1]) + 1)
                self.assertEqual(run.pastes[-1], PICTURES[name][2])

    def test_a_wrapped_draft_with_a_picture_is_read(self):
        message = f"Look at this picture {'and think well ' * 12}{PICTURE} {'then reply with one word only ' * 6}OK"
        for version, name, screen, width in each(['picture-wrap-60']):
            with self.subTest(version=version):
                entry = dict(CODEX, agent_version=version)
                with self.assertRaisesRegex(RuntimeError, 'cannot verify the Codex input box'):
                    terminal_input.prompt_draft(entry, Screen(screen, width), _blank_hint=True)
                empty = terminal_input.prompt_draft(entry, Screen(idle(version, name), width))
                draft = terminal_input.prompt_draft(dict(entry, codex_idle_status=empty.codex_status),
                                                    Screen(screen, width), _blank_hint=True)
                self.assertEqual(terminal_input._codex_picture_labels(draft, message),
                                 message.replace(PICTURE, '[Image #1]'))
                self.assertIsNone(terminal_input._codex_picture_labels(draft, message.replace('word', 'work')))

    def test_a_picture_that_does_not_show_stops_the_pastes(self):
        for version, name, screen, width in each(['picture-text-120', 'picture-text-60']):
            with self.subTest(version=version, name=name):
                self.step = .5
                run = PictureScreen(idle(version, name), width, ['See', 'See', screen])
                with self.assertRaises(terminal_input.DraftUnverified):
                    terminal_input.submit(dict(CODEX, agent_version=version), PICTURES[name][0], run)
                self.assertEqual(run.count, 2)
                self.assertNotIn('Enter', run.keys)

    def test_another_draft_with_a_picture_is_refused(self):
        for version, name, screen, _ in each(['picture-text-120', 'picture-text-60']):
            for old, new in (('and tell', 'and sell'), ('OK', 'OK z'), ('#1]', '#2]'), ('See ', '')):
                with self.subTest(version=version, name=name, new=new):
                    changed = new.join(screen.rsplit(old, 1))
                    self.assertNotEqual(changed, screen)
                    self.refuse_picture(version, name, changed)

    def test_a_hint_under_a_draft_with_a_picture_is_refused(self):
        for version, name, screen, _ in each(['picture-text-120', 'picture-text-60', 'picture-status-60']):
            for hint in ('  Paste pending. Review the draft before sending.', '  ctrl+c again to quit',
                         '  esc again to edit previous message', '  reverse-i-search: '):
                with self.subTest(version=version, name=name, hint=hint):
                    self.assertTrue(screen.endswith('\n') and not screen.endswith('\n\n'))
                    self.refuse_picture(version, name, screen + hint + '\n')

    def test_a_hint_that_reads_like_a_wrapped_status_is_refused(self):
        for version, name, screen, _ in each(['picture-text-60', 'picture-word-wrap-60']):
            rows = screen.rstrip('\n').split('\n')
            for hint in ('  ctrl+c again to quit', '  · Paste pending. Review the draft before sending.'):
                with self.subTest(version=version, name=name, hint=hint):
                    self.refuse_picture(version, name, '\n'.join([*rows[:-1], rows[-1] + ' ·', hint, '']))
            if name == 'short-status-60':  # A pane that grew after the empty box has room for a hint under two rows.
                for hint in ('  Paste pending.', '  ctrl+c again to quit', '  tab to queue message'):
                    with self.subTest(version=version, name=name, hint=hint, status='both rows'):
                        self.refuse(version, name, '\n'.join([*rows, hint, '']), TWO_ROW_STATUS[name])
            with self.subTest(version=version, name=name, status='changed'):
                self.refuse_picture(version, name, screen.replace('probe-1 default', 'probe-2 default'))

    def test_a_long_text_with_a_picture_is_confirmed_by_the_full_text(self):
        full = '[Image #1] ' + 'word ' * 239 + 'done.'
        for version, name, _, _ in each(['picture-long-120']):
            with self.subTest(version=version, tab='with a conversation'):
                run, send = self.picture(version, name)
                with patch('injected_prompts.anchor', return_value=('file', 7)) as anchor, \
                        patch.object(terminal_input, '_confirm_transcript', return_value=None) as confirm:
                    send()
                self.assertEqual((anchor.call_count, run.keys.count('Enter')), (1, 1))
                self.assertEqual(confirm.call_args.args[1:3], (full, ('file', 7)))
            with self.subTest(version=version, tab='new'):
                run, send = self.picture(version, name, pending_conversation=True)
                with patch.object(terminal_input, '_confirm_new_codex', return_value=None) as confirm:
                    send()
                self.assertEqual((confirm.call_args.args[1], run.keys.count('Enter')), (full, 1))
            with self.subTest(version=version, tab='not in the transcript'):
                run, send = self.picture(version, name)
                with patch.object(terminal_input, '_confirm_transcript',
                                  side_effect=terminal_input.DeliveryUncertain('no record')), \
                        self.assertRaises(terminal_input.DeliveryUncertain):
                    send()
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_mention_after_a_picture_label_needs_the_space(self):
        parts = terminal_input._codex_picture_parts(f'{PICTURE} @sam {PICTURE_2}')
        self.assertEqual(parts, [PICTURE, '@sam ', PICTURE_2])
        shown = terminal_input._codex_picture_text(parts[:2])
        self.assertEqual(shown, '[Image #1] @sam ')
        self.assertEqual(terminal_input.codex_send_menu(shown), 'after-space')
        self.assertEqual(terminal_input._codex_picture_text(parts), '[Image #1] @sam [Image #2] ')
        for version, name, screen, width in each(['picture-text-120']):
            with self.subTest(version=version, cursor='on the mention, so its menu is open'):
                self.step = .5
                run = PictureScreen(idle(version, name), width, ['[Image #1]', '[Image #1] @sam', screen])
                with self.assertRaises(terminal_input.DraftUnverified):
                    terminal_input.submit(dict(CODEX, agent_version=version), f'{PICTURE} @sam {PICTURE_2}', run)
                self.assertEqual(run.count, 2)
                self.assertNotIn('Enter', run.keys)

    def test_only_a_picture_leaves_out_the_hint_row(self):
        for version, name, screen, _ in each(['one-row-120', 'one-row-60']):
            with self.subTest(version=version, name=name):
                self.refuse(version, name, screen[:-1])
        # Except a status of two rows: it takes the hint row too, and is then the status of the empty box (B1728).

    def test_a_typed_label_is_not_read_as_a_picture(self):
        for version, name, screen, width in each(['picture-text-120']):
            entry = dict(CODEX, agent_version=version)
            status = terminal_input.prompt_draft(entry, Screen(idle(version, name), width)).codex_status
            shown = PictureScreen(screen, width, [screen]).one_row(screen, '[Image #1] See [Image #1]')
            draft = terminal_input.prompt_draft(dict(entry, codex_idle_status=status), Screen(shown, width),
                                                _blank_hint=True)
            self.assertIn('[Image #1] See [Image #1]', draft[-1])
            self.assertIsNone(terminal_input._codex_picture_labels(draft, f'{PICTURE} See [Image #1]'))

    def test_a_real_search_or_menu_with_a_picture_is_refused(self):
        for version in VERSIONS:
            with self.subTest(version=version, screen='search'):
                rows = plain(load(version, 'picture-search-120'))
                self.assertIn('  reverse-i-search: ', rows)
                self.assertIn('› See [Image #1] and tell me OK', [row.rstrip() for row in rows])
                self.refuse_picture(version, 'picture-text-120', load(version, 'picture-search-120'), (1, 1, 20, 39))
            with self.subTest(version=version, screen='menu'):
                self.assertIn('› See [Image #1] and tell @sam', [row.rstrip() for row in plain(load(version, 'picture-menu-120'))])
                self.refuse_picture(version, 'picture-text-120', load(version, 'picture-menu-120'), (1, 1, 30, 37),
                                    PICTURES['picture-mention-60'][0])

    def test_a_cursor_off_the_last_word_with_a_picture_is_refused(self):
        for version, name, screen, width in each(['picture-text-60', 'picture-mention-60']):
            column, row = cursor(screen, width)
            for state in ((0, 1, column, row), (1, 0, column, row), (1, 1, 8, row), (1, 1, column, row - 1)):
                with self.subTest(version=version, name=name, state=state):
                    self.refuse_picture(version, name, state=state)

    def test_a_typed_label_or_a_command_with_a_picture_stays_for_review(self):
        self.step = .5
        for version, name, screen, width in each(['picture-text-120']):
            for before, after in (('See [Image #1]', 'OK'), ('/rename', 'x')):
                with self.subTest(version=version, before=before):
                    boxes = [before, f'{before} [Image #1]', screen]
                    run = PictureScreen(idle(version, name), width, boxes)
                    boxes[-1] = run.one_row(screen, f'{before} [Image #1] {after}')
                    run = PictureScreen(idle(version, name), width, boxes)
                    with self.assertRaises(terminal_input.DraftUnverified):
                        terminal_input.submit(dict(CODEX, agent_version=version), f'{before} {PICTURE} {after}', run)
                    self.assertTrue(run.count)
                    self.assertNotIn('Enter', run.keys)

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

    def test_each_real_draft_in_the_filled_box_gets_one_enter(self):
        for version, name, screen, width in each(FILLED):
            with self.subTest(version=version, name=name):
                self.assertFalse(rules(plain(screen), width))
                run = Screen(idle(version, name), width, screen)
                terminal_input.submit(dict(CODEX, agent_version=version), FILLED[name], run)
                self.assertEqual(run.pastes, [FILLED[name]])
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_command_in_the_filled_box_gets_one_enter(self):
        cases = [(name, message, name.replace('args-', 'args-after-')) for name, message in FILLED_COMMANDS.items()]
        cases += [(f'command-fill-{width}', '/status', f'fill-command-panel-{width}') for width in (120, 60, 40)]
        for version in VERSIONS:
            for name, message, after in cases:
                with self.subTest(version=version, name=name):
                    width = width_of(name)
                    run = CommandScreen(load(version, f'fill-empty-{width}'), width, load(version, name),
                                        load(version, after))
                    terminal_input.submit(dict(CODEX, agent_version=version), message, run)
                    self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_filled_box_that_is_not_exact_is_refused(self):
        other = '\x1b[48;2;45;48;51m'
        for version, name, screen, _ in each(['fill-one-row-120', 'fill-one-row-60', 'fill-one-row-40']):
            rows = screen.split('\n')
            draft = next(index for index, row in enumerate(plain(screen)) if row.startswith('›'))
            status = rows[draft + 2]
            self.assertTrue(rows[draft - 1].endswith(FILL))
            self.assertEqual((rows[draft + 1], rows[-2:]), ('', ['', '']))
            self.assertIn('\x1b[49m  ', status)
            for label, changed in (
                    ('no fill', [row.replace(FILL, '') for row in rows]),
                    ('no fill above the draft', [*rows[:draft - 1], '', *rows[draft:]]),
                    ('text above the draft', [*rows[:draft - 1], FILL + 'text', *rows[draft:]]),
                    ('another fill above the draft', [*rows[:draft - 1], other, *rows[draft:]]),
                    ('a gap in the fill above the draft', [*rows[:draft - 1], FILL + '  \x1b[49m  ' + FILL, *rows[draft:]]),
                    ('unfilled spaces above the draft', [*rows[:draft - 1], '  ' + FILL, *rows[draft:]]),
                    ('part of the fill above the draft', [*rows[:draft - 1], FILL + '   \x1b[49m', FILL + rows[draft],
                                                          *rows[draft + 1:]]),
                    ('a second filled row above the draft', [*rows[:draft - 2], FILL, *rows[draft - 1:]]),
                    ('a fill after the status row', [*rows[:draft + 2], status + FILL, *rows[draft + 3:]]),
                    ('another fill after the status row', [*rows[:draft + 2], status + other, *rows[draft + 3:]]),
                    ('a filled second status row', [*rows[:draft + 2], status, FILL + '  more status\x1b[49m',
                                                    *rows[draft + 3:]]),
                    ('a filled last row', [*rows[:-2], FILL, '']),
                    ('another fill in the draft', [*rows[:draft], rows[draft].replace('with', other + 'with' + FILL),
                                                   *rows[draft + 1:]]),
                    ('no fill below the draft', [*rows[:draft + 1], '\x1b[49m', *rows[draft + 2:]]),
                    ('no blank row below the draft', [*rows[:draft + 1], *rows[draft + 2:], '']),
                    ('a status row with the fill', [*rows[:draft + 2], status.replace('\x1b[49m', ''),
                                                    *rows[draft + 3:]]),
                    ('a status row with part of the fill', [
                        *rows[:draft + 2], status.replace('\x1b[49m  ', '  \x1b[49m'), *rows[draft + 3:]]),
                    ('an unknown status row', [*rows[:draft + 2], '\x1b[49m  ctrl+c again to quit', *rows[draft + 3:]]),
                    ('an unknown last row', [*rows[:-2], '  ctrl+c again to quit', '']),
                    ('a menu that Tether does not know', [*rows[:draft - 2], '  a menu row', *rows[draft - 1:]])):
                with self.subTest(version=version, name=name, label=label):
                    self.assertNotEqual(changed, rows)
                    self.refuse(version, name, '\n'.join(changed), FILLED[name])
            column, row = cursor(screen, width_of(name))
            for state in ((0, 1, column, row), (1, 0, column, row), (1, 1, column, row - 1), (1, 1, column, row + 1),
                          (1, 1, 8, row)):
                with self.subTest(version=version, name=name, state=state):
                    self.refuse(version, name, screen, FILLED[name], state)

    def test_a_filled_box_that_is_not_exact_has_no_other_way_to_enter(self):
        # A hint row or an open command menu proves a box without a fill, so a wrong fill must refuse before that.
        other = '\x1b[48;2;45;48;51m'
        for version, name, screen, width in each(['fill-one-row-60', 'command-fill-60']):
            message = '/status' if name.startswith('command') else FILLED[name]
            start = f'fill-empty-{width}'
            rows = screen.split('\n')
            if message != '/status':
                rows[-2] = '  ⚠ 1 warning · \x1b[1mf2\x1b[0m to view'
            draft = max(index for index, row in enumerate(plain(screen)) if row.startswith('›'))
            word = message[1:4]
            with self.subTest(version=version, name=name, label='exact'):
                run = CommandScreen(load(version, start), width, '\n'.join(rows), load(version, start))
                terminal_input.submit(dict(CODEX, agent_version=version), message, run)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)
            for label, changed in (
                    ('another fill in the draft', [*rows[:draft], rows[draft].replace(word, other + word + FILL),
                                                   *rows[draft + 1:]]),
                    ('a filled status row', [*rows[:draft + 2], rows[draft + 2].replace('\x1b[49m', '') + '\x1b[49m',
                                             *rows[draft + 3:]]),
                    ('no fill above the draft', [*rows[:draft - 1], '\x1b[49m', FILL + rows[draft], *rows[draft + 1:]]),
                    ('part of the fill above the draft', [*rows[:draft - 1], FILL + '   \x1b[49m', FILL + rows[draft],
                                                          *rows[draft + 1:]]),
                    ('text above the draft', [*rows[:draft - 1], FILL + 'text', *rows[draft:]]),
                    ('no fill below the draft', [*rows[:draft + 1], '\x1b[49m', *rows[draft + 2:]])):
                with self.subTest(version=version, name=name, label=label):
                    self.assertNotEqual(changed, rows)
                    self.refuse(version, start, '\n'.join(changed), message)

    def test_an_empty_filled_box_that_is_not_exact_gets_no_paste(self):
        for version, name, screen, width in each([f'fill-empty-{width}' for width in (120, 60, 40)]):
            with self.subTest(version=version, name=name):
                rows = screen.split('\n')
                box = next(index for index, row in enumerate(plain(screen)) if row.startswith('›'))
                self.assertTrue(rows[box - 1].endswith(FILL))
                rows[box - 1:box + 1] = [FILL + '   \x1b[49m', FILL + rows[box]]
                run, commands = Screen('\n'.join(rows), width, load(version, f'fill-one-row-{width}')), []

                def record(command, run=run, commands=commands, **kwargs):
                    commands.append(command[1])
                    return run(command, **kwargs)

                with self.assertRaisesRegex(RuntimeError, 'cannot verify the Codex input box'):
                    terminal_input.submit(dict(CODEX, agent_version=version), 'Reply with OK.', record)
                self.assertNotIn('paste-buffer', commands)
                self.assertEqual(run.keys, [])

    def test_the_browsing_footer_under_the_filled_box_is_not_a_panel(self):
        # Codex keeps the box while the user looks through the transcript (prompt_navigation.rs of 0.180.0).
        for hints in ([('↑↓/jk', 'scroll'), ('←→/hl', 'prompts'), ('↵', 'rewind'), ('esc', 'back')], [('esc', 'back')]):
            footer = '\x1b[49m  \x1b[38;2;99;168;248mBrowsing' + ''.join(
                f'\x1b[0;2m · \x1b[0;1m\x1b[38;2;221;221;221m{key}\x1b[0;2m {action}' for key, action in hints) + '\x1b[0m'
            for version, name, screen, width in each(['command-fill-120', 'command-fill-60']):
                for blank_rows in (0, 1):
                    with self.subTest(version=version, name=name, hints=len(hints), blank_rows=blank_rows):
                        status = max(index for index, row in enumerate(plain(screen))
                                     if row.startswith('  probe-1 default'))
                        after = '\n'.join([*screen.split('\n')[:status], footer, *[''] * blank_rows, ''])
                        self.assertRegex(footer, terminal_input._CODEX_PANEL_LEGEND)
                        run = CommandScreen(load(version, f'fill-empty-{width}'), width, screen, after)
                        with self.assertRaises(terminal_input.DeliveryUncertain) as raised:
                            terminal_input.submit(dict(CODEX, agent_version=version), '/status', run)
                        self.assertNotIsInstance(raised.exception.__cause__, IndexError)
                        self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_real_panel_under_a_chat_message_with_the_fill_is_a_panel(self):
        # A sent message in the chat keeps the prompt marker and the fill, and the panel is drawn below it.
        for version, name, screen, width in each(['fill-command-panel-120', 'fill-command-panel-60']):
            for below in ('', '  a row of the answer'):
                with self.subTest(version=version, name=name, below=below):
                    rows = screen.split('\n')
                    message = [FILL, FILL + '\x1b[1m›\x1b[0m' + FILL + ' Reply with OK.', '', '\x1b[49m' + below]
                    after = '\n'.join([*message, *rows[len(message):]])
                    run = CommandScreen(load(version, f'fill-empty-{width}'), width,
                                        load(version, f'command-fill-{width}'), after)
                    terminal_input.submit(dict(CODEX, agent_version=version), '/status', run)
                    self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_typed_status_row_does_not_end_the_filled_box(self):
        for version, name, screen, width in each(['fill-lookalike-60']):
            with self.subTest(version=version):
                draft = terminal_input.prompt_draft(dict(CODEX, agent_version=version), Screen(screen, width),
                                                    _blank_hint=True)
                self.assertIn('probe-1 default · /tmp/wsample00', draft[-1])
                self.refuse(version, name, screen, 'Reply OK.')

    def test_a_short_draft_on_the_last_row_is_refused(self):
        # Codex draws the box with no footer while it starts.
        for version, name, screen, width in each(['fill-one-row-60']):
            at = cursor(screen, width)
            for state in (None, (1, 1, *at)):
                with self.subTest(version=version, state=state):
                    self.refuse(version, name, screen[:screen.index('\x1b[49m  ')], FILLED[name], state)

    def refuse_tall(self, version, name, screen, message=None, state=None):
        self.refuse(version, name, screen, message or TALL[name][0], state or (1, 1, *TALL[name][2]))

    def test_each_real_tall_draft_gets_one_enter(self):
        for version, name, screen, width in each(TALL):
            with self.subTest(version=version, name=name):
                message, _, at = TALL[name]
                run = Screen(idle(version, name), width, screen, (1, 1, *at))
                with patch.object(terminal_input, '_confirm_transcript', return_value=None) as confirm:
                    terminal_input.submit(dict(CODEX, agent_version=version), message, run)
                self.assertEqual(confirm.called, name == 'fill-tall-60')
                self.assertEqual(run.pastes, [message])
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_tall_draft_that_does_not_match_is_refused(self):
        for version, name, screen, _ in each(TALL):
            column, row = TALL[name][2]
            with self.subTest(version=version, name=name):
                self.refuse_tall(version, name, screen, TALL[name][0].replace('Reply', 'reply'))
                for state in ((1, 0, column, row), (0, 1, column, row), (1, 1, column, row - 1), (1, 1, 2, row)):
                    self.refuse_tall(version, name, screen, state=state)

    def test_a_tall_box_that_is_not_the_full_height_is_refused(self):
        # With six more rows on the screen Codex allows a taller box, so something else hides the footer.
        for version, name, screen, _ in each(TALL):
            column, row = TALL[name][2]
            with self.subTest(version=version, name=name):
                self.refuse_tall(version, name, '\n' * 6 + screen, state=(1, 1, column, row + 6))

    def test_a_tall_filled_box_that_is_not_exact_is_refused(self):
        for version, name, screen, _ in each(['fill-full-60', 'fill-tall-60']):
            rows = screen.rstrip('\n').split('\n')
            for label, last in (('text', rows[-1] + '  ctrl+c again to quit'), ('no fill', '\x1b[49m'),
                                ('another fill', '\x1b[48;2;1;2;3m')):
                with self.subTest(version=version, name=name, last=label):
                    self.refuse_tall(version, name, '\n'.join([*rows[:-1], last, '']))

    def test_a_hint_in_the_only_footer_row_is_refused(self):
        for version, name, screen, _ in each(['squeezed-60', 'fill-squeezed-60']):
            rows = screen.rstrip('\n').split('\n')
            self.assertIn('probe-1 default', rows[-1])
            for hint in ('ctrl+c again to quit', 'Paste pending.', 'reverse-i-search: row'):
                with self.subTest(version=version, name=name, hint=hint):
                    status = rows[-1][:rows[-1].index('\x1b[38;')] + hint
                    self.refuse_tall(version, name, '\n'.join([*rows[:-1], status, '']))

    def test_a_picture_with_no_footer_is_refused(self):
        for version, name, screen, width in each(['fill-full-60']):
            for label, allowed in (('[Picture #1]', True), ('[Image #1]', False)):
                with self.subTest(version=version, label=label):
                    lines = screen.replace('row 5', label)
                    rows = plain(lines)
                    block = terminal_input._codex_status_block(rows, 1, len(rows) - 1, None)
                    self.assertEqual(block, [] if allowed else None)

    def test_a_command_in_a_box_with_no_footer_passes_the_same_checks(self):
        # The menu check for a "/command" must not accept a box that _codex_blank_hint refuses (review r1).
        command = '/rename probe name'
        for version, name, screen, width in each(FILLED_COMMANDS):
            at = cursor(screen, width)
            short = screen[:screen.index('\x1b[49m  ')]
            for state in ((0, 0, 0, 0), (1, 1, *at)):
                with self.subTest(version=version, name=name, state=state):
                    self.refuse(version, name, short, command, state)
        for version, _, screen, width in each(['fill-tall-60']):
            tall = screen.replace('line 23', '/rename x')
            self.assertNotEqual(tall, screen)
            dim = tall.replace('\x1b[1m›', '\x1b[2m›')
            picture = tall.replace('line 30', '[Image #1]')
            self.assertTrue(dim != tall != picture)
            for label, shown, at, ends in (('real', tall, (10, 38), 39), ('no cursor', tall, None, None),
                                           ('cursor elsewhere', tall, (2, 36), None), ('disabled', dim, (10, 38), None),
                                           ('picture', picture, (10, 38), None)):
                with self.subTest(version=version, label=label):
                    lines = plain(shown)
                    start = next(index for index, row in enumerate(lines) if row.startswith('›'))
                    self.assertEqual(terminal_input._codex_draft_end(
                        lines, shown.splitlines(), start, width=width, cursor=at, menu='arguments'), ends)

    def test_a_late_arrow_is_waited_for(self):
        # Codex drew the rows first and the ↑ up to 1.8 s later. The rows alone read as another message.
        message = numbered('row', 6)
        for version, _, late, width in each(['late-arrow-60']):
            for wait in (0, 2, terminal_input.PASTE_BUDGET + 1):
                with self.subTest(version=version, wait=wait):
                    after, start = load(version, 'late-arrow-after-60'), self.now
                    run = Screen(load(version, 'squeezed-empty-60'), width, late)

                    def draw(command, run=run, after=after, shown=start + wait, **kwargs):
                        if self.now >= shown:
                            run.typed = after
                            run.screen = after if run.pasted else run.screen
                        return run(command, **kwargs)

                    with patch.object(terminal_input, '_confirm_transcript', return_value=None):
                        if wait < terminal_input.PASTE_BUDGET:
                            terminal_input.submit(dict(CODEX, agent_version=version), message, draw)
                        else:
                            with self.assertRaises(terminal_input.DraftUnverified):
                                terminal_input.submit(dict(CODEX, agent_version=version), message, draw)
                    self.assertEqual(run.keys.count('Enter'), int(wait < terminal_input.PASTE_BUDGET), run.keys)

    def test_a_closed_command_menu_in_the_filled_box_is_refused(self):
        for version in VERSIONS:
            for width in (120, 60):
                with self.subTest(version=version, width=width):
                    screen = load(version, f'command-fill-{width}')
                    self.refuse(version, f'fill-empty-{width}', screen.replace('/status ', '/statusline '), '/status')


if __name__ == '__main__':
    unittest.main()

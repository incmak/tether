"""B1669: an idle Codex tab with a draft and no warnings leaves the hint row blank. The status block alone verifies the
box only inside Codex's exact frame, with that blank last row and no open menu. Real captures:
fixtures/codex_*_no_hint/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from own_time import own_time

import footer
import terminal_input
from test_codex_0177_draft import CODEX, MESSAGES as DRAFTS, Pane
from test_codex_0177_frame import FakeTmux

VERSIONS = ('0.177.3', '0.180.0')
MESSAGES = {
    'one-row-120': 'Reply with OK.', 'one-row-60': 'Reply with OK.', 'wrapped-status-60': 'Reply with OK.',
    'two-rows-120': DRAFTS['two-rows-120'],
    'lookalike-60': 'Reply OK.\n' + '─' * 60 + '\n  probe-1 default · /tmp/wsample00',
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


class CodexNoHintTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.now = 1000.0
        self.enterContext(own_time(terminal_input, monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds):
        self.now += max(seconds, .01)

    def refuse(self, version, name, screen, message=None):
        run = Pane(idle(version, name), width_of(name), screen)
        with self.assertRaises(terminal_input.DraftUnverified):
            terminal_input.submit(dict(CODEX, agent_version=version), message or MESSAGES[name], run)
        self.assertTrue(run.pasted)
        self.assertNotIn('Enter', run.keys)

    def test_each_real_draft_gets_one_enter(self):
        for version, name, screen, width in each():
            with self.subTest(version=version, name=name):
                self.assertEqual(plain(screen)[-1], '')
                run = Pane(idle(version, name), width, screen)
                terminal_input.submit(dict(CODEX, agent_version=version), MESSAGES[name], run)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_every_reader_finds_the_box(self):
        for version, name, screen, width in each():
            with self.subTest(version=version, name=name):
                entry = dict(CODEX, agent_version=version)
                start = rules(plain(screen), width)[0] + 1
                self.assertEqual(terminal_input.codex_composer_row(plain(screen)), start)
                self.assertEqual(terminal_input.codex_verified_capture(entry, FakeTmux(screen, width))[2], start)
                seen = terminal_input.prompt_draft(entry, FakeTmux(screen, width), read_only=True)
                exact = terminal_input.prompt_draft(entry, FakeTmux(screen, width))
                self.assertEqual([row.strip() for row in seen], [row.strip() for row in exact])
        for version, name, screen, width in each(['menu-120']):
            self.assertIsNone(terminal_input.codex_composer_row(plain(screen), width))

    def test_a_typed_rule_and_status_row_are_draft_text(self):
        for version, name, screen, width in each(['lookalike-60']):
            with self.subTest(version=version, name=name):
                draft = terminal_input.prompt_draft(dict(CODEX, agent_version=version), FakeTmux(screen, width))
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

    def test_the_footer_keeps_its_last_status_row(self):
        for version, name, screen, width in each(['wrapped-status-60']):
            with self.subTest(version=version, name=name):
                context = 'Context 7% used'.join(screen.replace('Context 0% used', 'x').rsplit(version, 1))
                context = context.replace('probe-1 default', 'GPT-6.2-Sol low')
                self.assertEqual(footer.codex_screen(context).get('context'), {'percent': 7})
                lines = [row.replace('probe-1 default', 'GPT-6.2-Sol low') for row in plain(screen)
                         if not re.match(r'\s+[⠀-⣿]', row)]  # Sleep knows only the last frame of the startup logo.
                start = rules(lines, width)[0] + 1
                self.assertTrue(terminal_input.codex_blank_hint(lines, start, start + 1, width))

                def idle_rows(rows):
                    return terminal_input._idle_status_rows(
                        'codex', '\n'.join(rows) + '\n', {'/tmp/wsample00'}, None, None, width)

                short = [*lines[:-3], '  GPT-6.2-Sol low · /tmp/wsample00 · Context 7% used', '']
                self.assertTrue(idle_rows(short))
                self.assertFalse(idle_rows([*short[:-1], '  Working on it', '']))


if __name__ == '__main__':
    unittest.main()

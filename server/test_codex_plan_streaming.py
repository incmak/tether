"""B1817: in 40 columns a draft typed during a Codex turn in Plan mode leaves "tab to queue   Plan mode" on the hint row.
Tether must verify that box and press Enter once. Real captures: fixtures/codex_*_plan_streaming/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import unittest
from unittest.mock import patch

from own_time import own_time

import terminal_input
from test_codex_0177_draft import CODEX
from test_codex_no_hint import plain
from test_codex_one_space import Sent
from test_codex_spaced_model import IDLE, load as load_idle
from test_codex_streaming import with_last_row

MESSAGE = 'Reply with OK.'
CASES = [(version, name) for version in ('0.177.3', '0.180.0') for name in ('stream', 'empty')]
QUEUE = '  \x1b[1mtab\x1b[0m to queue'
# Every row with the short hint, the label and no interrupt key that Hints::fit in passive_hints.rs can leave.
ROWS = ('  tab to queue                Plan mode', '  tab to queue Plan mode', '  tab to queue      Plan mode · ⚠ 1',
        '  tab to queue     Plan mode · ⚠ 12 · f2', '  tab to queue  Plan mode · 98% context left',
        '  tab to queue Plan mode · 98% context left · ⚠ 1')


def load(version, name, part):
    folder = Path(__file__).with_name('fixtures') / f'codex_{version}_plan_streaming'
    return (folder / f'{name}-{part}-40.ansi').read_text(encoding='utf-8')


class CodexPlanStreamingTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.now = 1000.0
        self.enterContext(own_time(terminal_input, monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds):
        self.now += max(seconds, .01)

    def send(self, version, name, draft=None):
        run = Sent(load(version, name, 'before'), draft or load(version, name, 'draft'), load(version, name, 'sent'), 40)
        try:
            with patch('agents.codex_recheck', return_value=None):
                terminal_input.submit(dict(CODEX, agent_version=version), MESSAGE, run)
        finally:
            self.keys, self.pastes = run.keys, run.pastes

    def test_a_message_is_sent_with_one_enter(self):
        for case in CASES:
            with self.subTest(case=case):
                self.assertEqual(plain(load(*case, 'draft'))[-1], ROWS[0])
                self.send(*case)
                self.assertEqual((self.pastes, self.keys.count('Enter')), ([MESSAGE], 1))

    def test_every_row_that_codex_can_draw(self):
        draft = load('0.177.3', 'stream', 'draft')
        for row in ROWS:
            with self.subTest(row=row):
                screen = with_last_row(draft, row.replace('  tab to queue', QUEUE))
                self.send('0.177.3', 'stream', screen)
                self.assertEqual(self.keys.count('Enter'), 1)
                self.assertTrue(terminal_input.codex_screen_working('\n'.join(plain(screen))))

    def test_a_row_that_does_not_match_gets_no_enter(self):
        draft = load('0.177.3', 'stream', 'draft')
        for end in ('Plan mode', '  Plan mode x', '  Plan model', '  x Plan mode', ' · Plan mode', '  Plan mode ⚠ 1',
                    '  Plan mode · ⚠ x', '  Plan mode · ⚠ 1 now', '  Plan mode · ⚠ 1 · 98% context left', ' it  Plan mode'):
            with self.subTest(end=end):
                with self.assertRaises(RuntimeError):
                    self.send('0.177.3', 'stream', with_last_row(draft, QUEUE + end))
                self.assertNotIn('Enter', self.keys)

    def test_the_idle_guards_refuse_the_row(self):
        # Sleep, restart and tidy close a tab after this read.
        for version, name in CASES:
            for exact in (False, True):
                with self.subTest(version=version, name=name, exact=exact), self.assertRaises(RuntimeError):
                    terminal_input._captured_draft(dict(CODEX, agent_version=version), None, load(version, name, 'draft'),
                                                   read_only=True, exact=exact, pane_width=40)
        name, width, version, _ = next(case for case in IDLE if case[1] == 120)
        rows = plain(load_idle(name))
        folder = f'/tmp/x9999-codex-{version}-w{width}/sample-project-folder'
        idle = lambda last: terminal_input._idle_status_rows(
            'codex', '\n'.join([*rows[:-1], last]), {folder}, None, None, width)
        self.assertTrue(idle(rows[-1]))
        for row in ROWS:
            with self.subTest(row=row):
                self.assertFalse(idle(row))


if __name__ == '__main__':
    unittest.main()

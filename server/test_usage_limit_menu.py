"""Claude 2.1.358's usage-limit menu, from real captures (B159)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import terminal_input

FIXTURES = Path(__file__).with_name('fixtures')
CAPTURES = FIXTURES / 'claude_2.1.358_usage_limit'
PANE = {'id': '%7', 'agent': 'claude', 'thread': 'thread'}


def read(name):
    return (CAPTURES / (name + '.ansi')).read_text()


class Screen:
    """A fake pane: Escape moves it to the next capture."""

    def __init__(self, *names):
        self.screens, self.keys = [read(name) for name in names], []

    def __call__(self, args, **kwargs):
        if args[1] == 'send-keys':
            self.keys.append(args[-1])
            if len(self.screens) > 1:
                self.screens.pop(0)
        return subprocess.CompletedProcess(args, 0, self.screens[0] if args[1] == 'capture-pane' else '', '')


class UsageLimitMenuTests(unittest.TestCase):
    def clear(self, run, entry=PANE):
        with patch.object(terminal_input, 'screen_stamp', return_value=()), patch.object(terminal_input, 'verify'):
            return terminal_input.clear_usage_limit_menu(entry, run, sleep=lambda _: None)

    def test_only_the_menu_captures_match(self):
        plain = terminal_input.prompt_actions.plain
        found = {path.relative_to(FIXTURES).as_posix() for path in FIXTURES.rglob('*')
                 if path.suffix in ('.ansi', '.txt') and terminal_input.usage_limit_menu(plain(path.read_text(errors='replace')))}
        self.assertEqual(found, {f'{CAPTURES.name}/menu-{name}.ansi' for name in
                                 ('options-120', 'team-120', 'weekly-120', 'weekly-47', 'weekly-34')})

    def test_each_menu_reads_as_input_needed(self):
        """B1761: the menu is a question to the user. The wrapped narrow frames wait ATTENTION_DELAY first."""
        for name in ('options-120', 'team-120', 'weekly-120', 'weekly-47', 'weekly-34'):
            run, entry = Screen('menu-' + name), dict(PANE, owner_pid=1, writable=True)
            with self.subTest(name), patch.dict(terminal_input._attention_seen, clear=True), \
                    patch.object(terminal_input, 'screen_stamp', return_value=()), \
                    patch.object(terminal_input.time, 'monotonic', return_value=100.0) as clock:
                terminal_input.live_status(entry, run)
                clock.return_value += terminal_input.ATTENTION_DELAY + 1
                status = terminal_input.live_status(entry, run)
                self.assertEqual((status['state'], status['attention']['reason']), ('Input needed', 'menu'))
                self.assertEqual(run.keys, [])

    def test_one_escape_closes_each_menu(self):
        for menu, after in (('menu-options-120', 'auto-continue-120'), ('menu-team-120', 'after-escape-120'),
                            ('menu-weekly-120', 'after-escape-120'), ('menu-weekly-47', 'after-escape-47'),
                            ('menu-weekly-34', 'after-escape-47')):
            with self.subTest(menu):
                run = Screen(menu, after)
                self.assertTrue(self.clear(run))
                self.assertEqual(run.keys, ['Escape'])

    def test_no_key_on_another_screen_or_agent(self):
        for name, entry in (('after-escape-120', PANE), ('auto-continue-120', PANE),
                            ('menu-weekly-120', dict(PANE, agent='codex'))):
            with self.subTest(name, agent=entry['agent']):
                run = Screen(name)
                self.assertFalse(self.clear(run, entry))
                self.assertEqual(run.keys, [])

    def test_no_key_when_the_pane_no_longer_verifies(self):
        run = Screen('menu-weekly-120')
        refusal = terminal_input.ConversationChanged('The agent restarted.')
        with patch.object(terminal_input, 'screen_stamp', return_value=()), \
                patch.object(terminal_input, 'verify', side_effect=refusal), \
                self.assertRaises(terminal_input.ConversationChanged):
            terminal_input.clear_usage_limit_menu(PANE, run, sleep=lambda _: None)
        self.assertEqual(run.keys, [])

    def test_a_menu_that_stays_open_is_an_error(self):
        run = Screen('menu-weekly-120')
        with self.assertRaisesRegex(RuntimeError, 'did not close'):
            self.clear(run)
        self.assertEqual(run.keys, ['Escape'])

    def draft(self, name, hint=None):
        """The draft Tether reads when text sits in the box of a capture."""
        lines = read(name).split('\n')
        row = max(i for i, line in enumerate(lines) if terminal_input.prompt_actions.plain(line).startswith('\u276f'))
        lines[row] = lines[row].replace('\xa0', '\xa0continue', 1)
        frame = '\n'.join(lines)
        if hint:
            frame = frame.replace('esc to cancel', hint)
        lines = terminal_input.prompt_actions.plain(frame).split('\n')
        return terminal_input.claude_input_box(lines, row)

    def test_the_automatic_continue_notice_leaves_the_input_box_usable(self):
        for name in ('auto-continue-120', 'auto-continue-47', 'auto-continue-34'):
            with self.subTest(name):
                width = max(map(len, terminal_input.prompt_actions.plain(read(name)).split('\n')))
                self.assertEqual(width, int(name.rsplit('-', 1)[1]))
                self.assertTrue(self.draft(name))

    def test_another_hint_under_the_box_is_still_a_menu(self):
        self.assertFalse(self.draft('auto-continue-120', hint='esc to cancel \u00b7 enter to confirm'))


if __name__ == '__main__':
    unittest.main()

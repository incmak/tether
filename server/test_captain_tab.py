import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import subprocess
from types import SimpleNamespace
import unittest
from unittest import mock

import agent_captain_cli
import captain
import captain_rules
import captain_tab
import prompt_context
from test_captain import CaptainBase, PROJECT, until

OTHER = 'b' * 12


class CaptainTabTests(CaptainBase):
    def setUp(self):
        super().setUp()
        self.keys = []
        captain_tab._started.clear()
        for patch in (mock.patch.object(captain, 'get_captain', return_value=self.captain),
                      mock.patch.object(captain_tab, 'new_window_after', side_effect=self.window),
                      mock.patch.object(captain_tab.projects, 'session_project',
                                        side_effect=lambda session, *_, **__: ({'$1': PROJECT, '$2': OTHER}[session], ''))):
            patch.start()
            self.addCleanup(patch.stop)
        self.entries = [{'id': '%1', 'tmux_session': '$2', 'agent': 'claude'},
                        {'id': '%2', 'tmux_session': '$1', 'agent': 'claude', 'pane_name': 'Garden plan', 'thread': 't2'}]

    def window(self, pane, run, **more):
        self.keys.append(('window', pane, more['cwd']))
        return '%9'

    def run_tmux(self, argv, **_):
        if argv[1] == 'display-message':
            return subprocess.CompletedProcess(argv, 0, '%9\n', '')
        self.keys.append(argv[1:])
        return subprocess.CompletedProcess(argv, 0, '', '')

    def open(self, **body):
        return captain_tab.open_tab({'project': PROJECT, **body}, self.entries, self.run_tmux)

    def act(self, action, caller=None, **body):
        caller = caller or {'id': '%9', 'tmux_session': '$1', 'captain': PROJECT}
        return captain_tab.act({'action': action, **body}, caller, self.entries, run=self.run_tmux,
                               status=lambda entry: {'state': 'Working'}, last_reply=lambda entry: 'All planted.')

    def test_opening_starts_one_marked_tab_in_the_project(self):
        self.assertEqual(self.open(near='%1'), {'pane': '%9', 'thread': None, 'new': True})
        self.assertEqual(self.keys[0], ('window', '%2', str(self.repo)))  # beside a tab of the project, not beside %1
        self.assertIn(f'captain-{PROJECT}', self.keys[1])
        self.assertEqual(self.keys[2][-1], 'claude')

    def test_an_open_captain_is_used_again(self):
        self.entries.append({'id': '%7', 'tmux_session': '$1', 'agent': 'codex', 'captain': PROJECT, 'thread': 't7'})
        self.assertEqual(self.open(), {'pane': '%7', 'thread': 't7', 'new': False})
        self.assertEqual(self.keys, [])
        self.entries[-1].update(agent='shell', sleeping={'agent': 'codex', 'thread': 't7'})
        self.assertFalse(self.open()['new'])
        del self.entries[-1]['sleeping']  # its agent ended
        self.assertTrue(self.open()['new'])
        self.assertIn(['set-option', '-p', '-u', '-t', '%7', '@tether_role'], self.keys)

    def test_a_second_tap_uses_the_tab_that_still_starts(self):
        first = self.open()
        keys = len(self.keys)
        self.assertEqual(self.open(), first)  # the list of tabs can be older than the new tab
        self.entries.append({'id': '%9', 'tmux_session': '$1', 'agent': 'shell', 'captain': PROJECT})
        self.assertEqual(self.open(), first)
        with self.assertRaisesRegex(captain.CaptainError, 'starting'):
            self.open(text='Water the plants')
        self.assertEqual(len(self.keys), keys)
        with mock.patch.object(captain_tab, 'STARTING', -1):  # its agent never came, so it is a plain shell
            self.open()
        self.assertEqual(sum(key[0] == 'window' for key in self.keys), 2)

    def test_a_first_message_goes_with_a_new_tab(self):
        with mock.patch.object(captain_tab.delegate, 'write_prompt', return_value='/x/p.md') as wrote:
            self.open(text=' Water the plants ')
        wrote.assert_called_once_with('Water the plants')
        self.assertIn('/x/p.md', self.keys[2][-1])

    def test_it_stays_closed_while_captain_is_off(self):
        self.captain.switch(False, PROJECT)
        with self.assertRaises(captain.CaptainError):
            self.open()
        self.assertEqual(self.keys, [])

    def test_another_provider_takes_the_mark(self):
        captain_tab.follow({'id': '%7', 'captain': PROJECT}, '%8', self.run_tmux)
        self.assertIn(f'captain-{PROJECT}', self.keys[0])
        self.assertIn('%8', self.keys[0])
        self.assertEqual(self.keys[1], ['set-option', '-p', '-u', '-t', '%7', '@tether_role'])
        self.keys.clear()
        captain_tab.follow({'id': '%7'}, '%8', self.run_tmux)
        self.assertEqual(self.keys, [])

    def test_only_the_captain_tab_has_the_commands(self):
        with self.assertRaises(captain.CaptainError) as refused:
            self.act('status', caller={'id': '%2', 'tmux_session': '$1'})
        self.assertEqual(refused.exception.status, 403)

    def test_status_shows_helpers_and_tabs_with_rows_to_paste(self):
        self.assertIn('Garden plan', self.act('status'))
        self.assertIn('Started job 1', self.act('start', title='Fix a', task='Fix a.py'))
        until(lambda: self.job()['state'] == 'you' and not self.captain.running)
        text = self.act('status')
        self.assertIn('job 1 Fix a: waits for the person: Open a pull request?', text)
        self.assertTrue(text.endswith('```captain\n# Needs you\njob 1\n# Working now\ntab %2\n```'), text)
        self.assertIn('a.py +1 -1', self.act('show', job=1))
        self.assertEqual(self.act('tab', pane='%2'), 'All planted.')
        with self.assertRaises(captain.CaptainError):
            self.act('tab', pane='%1')  # another project

    def test_captain_brings_a_card_back_but_never_presses_it(self):
        self.captain.begin(PROJECT, self.wanted)
        until(lambda: self.job()['state'] == 'you' and not self.captain.running)
        with self.assertRaises(captain.CaptainError):
            self.act('ready', job=2)
        self.captain.answer(1, 'Not yet', self.job()['question']['id'])
        self.act('ready', job=1)
        self.assertEqual((self.job()['state'], self.job()['question']['kind']), ('you', 'ship'))
        for action in ('answer', 'merge', 'pause', 'drop', 'switch'):
            with self.assertRaises(captain.CaptainError):
                self.act(action, job=1, text='Open pull request')
        self.assertEqual(self.job()['state'], 'you')

    def test_a_job_of_another_project_is_not_there(self):
        self.captain.begin(PROJECT, self.wanted)
        self.captain.data['jobs'][0]['project'] = OTHER
        for action in ('show', 'tell', 'ready'):
            with self.assertRaises(captain.CaptainError):
                self.act(action, job=1, text='x')
        self.captain.data['jobs'][0]['project'] = PROJECT


class RulesTests(unittest.TestCase):
    def lines(self, role, session='chat-1'):
        tmux = lambda *args: SimpleNamespace(returncode=0, stdout=role + '\n')  # noqa: E731
        return captain_rules.hook_lines({'session_id': session}, '%7', tmux)

    def test_only_a_captain_tab_gets_the_rules_and_only_once(self):
        self.assertEqual(self.lines(''), [])
        self.assertEqual(self.lines('coordinator'), [])
        first = self.lines(f'captain-{PROJECT}')
        self.assertIn('agent_captain_cli.py', first[0])
        self.assertIn(prompt_context.SAME, self.lines(f'captain-{PROJECT}')[0])
        prompt_context.forget({'session_id': 'chat-1'})  # a new or compacted chat
        self.assertEqual(self.lines(f'captain-{PROJECT}'), first)

    def test_the_command_line(self):
        self.assertEqual(agent_captain_cli.arguments(['start', 'Fix a', '--task', 'x', '--pull', '7', '--workflow', 'review']),
                         {'action': 'start', 'title': 'Fix a', 'task': 'x', 'workflow': 'review', 'pull_request': 7})
        self.assertEqual(agent_captain_cli.arguments(['tell', '3', 'hi']), {'action': 'tell', 'job': 3, 'text': 'hi'})


if __name__ == '__main__':
    unittest.main()

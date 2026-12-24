"""Owned tabs whose agent exited reach the tab that opened them (B1673)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import shutil
import subprocess
import time
import unittest
from unittest import mock

import autonomy
import crashed_tabs
import helper_tabs
import procinfo
from test_tmux_isolation import private_tmux

NOW = 10000
SHELL = {1: (0, 'tmux'), 200: (1, 'zsh')}


def row(pane='%20', pid=200, dead=0, command='zsh', sleep='', name='B9 fix', **record):
    record = {'owner_pane': '%7', 'owner_thread': 'chat', 'sent_at': 1, **record}
    return f'{pane}\t{pid}\t{dead}\t{command}\t{sleep}\t{json.dumps(record)}\t{name}'


def tmux(*lines, code=0):
    return mock.Mock(return_value=subprocess.CompletedProcess([], code, '\n'.join(lines), ''))


class Owned(unittest.TestCase):
    def owned(self, *lines, processes=SHELL, thread='chat'):
        self.table = mock.Mock(return_value=processes)
        return crashed_tabs.owned('%7', thread, tmux(*lines), self.table, lambda: NOW)

    def test_names_helpers_and_handoff_tabs_at_an_idle_shell(self):
        for extra in ({}, {'kind': 'helper'}, {'kind': 'own'}, {'kind': 'helper', 'moved_by': 'user'}):
            with self.subTest(extra=extra):
                self.assertEqual(self.owned(row(**extra)), [{'pane': '%20', 'name': 'B9 fix'}])
        self.table.assert_called_once_with(fresh=True, strict=True)

    def test_leaves_out_every_other_tab(self):
        cases = {
            'agent runs': row(command='claude'), 'asleep': row(sleep='{}'), 'dead pane': row(dead=1),
            'another opener': row(owner_pane='%8'), 'the tab itself': row(pane='%7'),
            'moved out by the user': row(kind='own', moved_by='user'),
            'still starting': row(sent_at=NOW - 10), 'no start record': '%20\t200\t0\tzsh\t\t\tShell',
            'broken record': '%20\t200\t0\tzsh\t\t[1]\tShell', 'bad time': row(sent_at=True), 'short row': '%20\t200'}
        for case, line in cases.items():
            with self.subTest(case=case):
                self.assertEqual(self.owned(line), [])
                self.table.assert_not_called()
        self.assertEqual(self.owned(row(sent_at=NOW - 10, helper_thread='t')), [{'pane': '%20', 'name': 'B9 fix'}])

    def test_only_the_conversation_that_opened_the_tab_sees_it(self):
        # After /clear, close refuses the new conversation, so it must not be told to close the tab.
        for thread in ('other', None, ''):
            with self.subTest(thread=thread):
                self.assertEqual(self.owned(row(), thread=thread), [])
                self.assertEqual(self.owned(row(owner_thread=''), thread=None), [])
        self.assertEqual(self.owned(row(owner_thread=None), thread='other'), [{'pane': '%20', 'name': 'B9 fix'}])

    def test_a_shell_with_a_child_is_not_idle(self):
        # An ACP host, the launcher that waits for an update, or a command that the user runs.
        for processes in ({**SHELL, 201: (200, 'python3')}, {1: (0, 'tmux')}):
            self.assertEqual(self.owned(row(), processes=processes), [])

    def test_start_wait_matches_the_helper_poll(self):
        self.assertEqual(crashed_tabs.START_WAIT, helper_tabs.START_WAIT)


class Line(unittest.TestCase):
    def line(self, *lines, processes=SHELL, **options):
        with mock.patch.object(procinfo, 'table', return_value=processes):
            return crashed_tabs.line('%7', 'chat', tmux(*lines, **options))

    def test_the_line_is_short_and_counts_the_rest(self):
        self.assertIn('you opened: %20 "B9 fix". It crashed', self.line(row())[0])
        rows = [row(pane=f'%{n}', pid=n, name='x' * 80) for n in range(20, 25)]
        text, = self.line(*rows, processes={n: (1, 'zsh') for n in range(20, 25)})
        self.assertIn('and 2 more', text)
        self.assertLess(len(text), 500)

    def test_a_failed_read_never_stops_a_prompt(self):
        self.assertEqual(self.line(row(), code=1), [])
        slow = mock.Mock(side_effect=subprocess.TimeoutExpired('tmux', 2))
        self.assertEqual(crashed_tabs.line('%7', 'chat', slow), [])
        self.assertEqual(crashed_tabs.line('', 'chat', mock.Mock(side_effect=AssertionError)), [])
        with mock.patch.object(procinfo, 'table', side_effect=subprocess.TimeoutExpired('ps', 5)):
            self.assertEqual(crashed_tabs.line('%7', 'chat', tmux(row())), [])


class RealPane(unittest.TestCase):
    def test_the_owner_prompt_names_the_tab_after_its_agent_exits(self):
        private = private_tmux(self, 'crashed-')
        private.tmux('new-session', '-d', '-s', 'work', 'sh')
        owner = private.tmux('display-message', '-p', '-t', 'work', '#{pane_id}').stdout.strip()
        helper = private.tmux('new-window', '-d', '-P', '-F', '#{pane_id}', '-t', 'work', 'sh').stdout.strip()
        private.tmux('set-option', '-p', '-t', helper, '@chat_name', 'B9 fix')
        private.tmux('set-option', '-p', '-t', helper, '@tether_helper',
                     json.dumps({'owner_pane': owner, 'owner_thread': 'chat', 'sent_at': 1, 'kind': 'own'}))

        def until(shown, **data):
            data = {'cwd': '/work', 'prompt': 'hi', 'session_id': 'chat', **data}
            env = {'TMUX': '/fixture', 'TMUX_PANE': owner}
            for agent in ('claude', 'codex', 'antigravity'):
                for _ in range(100):
                    text = autonomy.hook_text(data, env, private.tmux, agent)
                    if (f'{helper} "B9 fix"' in text) == shown:
                        break
                    time.sleep(0.1)
                else:
                    self.fail(text)

        until(True)
        until(False, session_id='after-clear')
        until(False, agent_id='codex-subagent')
        private.tmux('send-keys', '-t', helper, f'{shutil.which("sleep")} 60', 'Enter')
        until(False)
        private.tmux('send-keys', '-t', helper, 'C-c')
        until(True)


if __name__ == '__main__':
    unittest.main()

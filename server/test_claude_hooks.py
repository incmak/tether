"""Hook capture uses isolated cache files; footer reads never touch tmux."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import claude_hooks
import helper_tabs
import footer
import paths
import procinfo
import server
from agent_browser_cli import note
from own_time import own_time


class HookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cache = Path(self.temp.name)
        self.transcript = self.cache / 'chat.jsonl'
        self.transcript.write_text('')
        self.config = {'agent': 'claude', 'thread': 'abc123', 'transcript': str(self.transcript)}
        self.screen = footer.parse('─' * 80 + '\n❯\n' + '─' * 80 + '\n⏸ plan mode on')
        self.screen.update(spinner={'verb': 'Old…', 'detail': '9s'}, running={'title': 'Old', 'command': 'old', 'elapsed': '9s'})
        self.env = patch.dict(os.environ, MOBILE_TMUX_CACHE=str(self.cache))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.path_patch = patch.object(paths, 'CACHE', self.cache)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)

    def feed(self, event, now=100, **extra):
        claude_hooks.capture(dict(session_id='abc123', hook_event_name=event, **extra), now)

    def read(self, now=110):
        return claude_hooks.overlay(self.config, self.screen, now)

    def cleared(self, *events, pane='%1', processes=None):
        """Feed (session, event, extra, now, process) rows; return what the hook asked to move."""
        with patch.object(claude_hooks.subprocess, 'Popen') as popen, patch.dict(os.environ, TMUX_PANE=pane), \
                patch.object(claude_hooks, 'claude_ancestor') as ancestor:
            for session, event, extra, now, process in events:
                ancestor.return_value = process
                claude_hooks.capture(dict(session_id=session, hook_event_name=event, **extra), now)
        return [tuple(call.args[0][3:]) for call in popen.call_args_list]

    def test_clear_moves_the_records_to_the_new_conversation_each_time(self):
        end = {'reason': 'clear'}
        start = {'source': 'clear'}
        me = [42, '500']
        self.assertEqual(self.cleared(('a', 'SessionEnd', end, 100.0, me), ('b', 'SessionStart', start, 102.0, me),
                                      ('b', 'SessionEnd', end, 200.0, me), ('c', 'SessionStart', start, 201.0, me)),
                         [('%1', 'a', 'b'), ('%1', 'b', 'c')])

    def test_nothing_moves_without_a_clear_by_the_same_claude_in_the_same_pane(self):
        end = ('a', 'SessionEnd', {'reason': 'clear'}, 100.0, [42, '500'])
        start = ('b', 'SessionStart', {'source': 'clear'}, 102.0, [42, '500'])
        resume = ('c', 'SessionStart', {'source': 'resume'}, 101.0, [42, '500'])
        for name, events in (
                ('resume', (end, ('b', 'SessionStart', {'source': 'resume'}, 102.0, [42, '500']))),
                ('another start in between', (end, resume, start)),
                ('another end in between', (end, ('c', 'SessionEnd', {'reason': 'resume'}, 101.0, [42, '500']), start)),
                ('other process', (end, start[:4] + ([43, '900'],))),
                ('no Claude process found', (end, start[:4] + (None,))),
                ('late', (end, start[:3] + (161.0, [42, '500']))),
                ('subagent', (end[:2] + ({'reason': 'clear', 'agent_id': 'x'},) + end[3:], start))):
            with self.subTest(name):
                self.assertEqual(self.cleared(*events), [])
        self.cleared(end)
        self.assertEqual(self.cleared(start, pane='%2'), [])

    def test_an_unreadable_note_moves_nothing_and_is_removed(self):
        start = ('b', 'SessionStart', {'source': 'clear'}, 102.0, [42, '500'])
        note = self.cache / 'hooks' / 'cleared' / '%1-42-500.json'
        for text in ('', '{', '[]', '{"session": "a"}', '{"session": 1, "at": 101.0}',
                     '{"session": "a", "at": "101"}', '{"session": "a", "at": NaN}'):
            with self.subTest(text=text):
                note.parent.mkdir(parents=True, exist_ok=True)
                note.write_text(text)
                self.assertEqual(self.cleared(start), [])
                self.assertFalse(note.exists())

    def test_the_detached_step_moves_the_records_and_logs_a_failure(self):
        with patch.object(helper_tabs, 'rebind') as rebind:
            claude_hooks.run_rebind('%1', 'a', 'b')
        self.assertEqual(rebind.call_args.args[:3], ('%1', 'a', 'b'))
        with patch.object(helper_tabs, 'rebind', side_effect=RuntimeError('busy')), \
                patch('syslog.syslog') as log:
            claude_hooks.run_rebind('%1', 'a', 'b')
        self.assertIn('busy', log.call_args.args[0])

    def test_claude_ancestor_is_the_nearest_claude_however_young(self):
        proc = self.cache / 'proc'
        for pid, parent, exe in ((900, 800, '/usr/bin/dash'), (800, 700, '/opt/claude/versions/2.1.358'),
                                 (700, 1, '/usr/bin/zsh')):
            (proc / str(pid)).mkdir(parents=True)
            (proc / str(pid) / 'stat').write_bytes(f'{pid} (x) S {parent} {"0 " * 17}{pid}0 0'.encode())
            (proc / str(pid) / 'exe').symlink_to(exe)
        with patch.object(os, 'getppid', return_value=900):
            self.assertEqual(claude_hooks.claude_ancestor(proc), [800, '8000'])
        with patch.object(os, 'getppid', return_value=700):
            self.assertIsNone(claude_hooks.claude_ancestor(proc))

    def test_resolution_keeps_only_last_32_digests_and_tracks_main_turns(self):
        for index in range(33):
            event = claude_hooks.RESOLVING_EVENTS[index % 3]
            self.feed(event, now=100 + index, tool_name='Bash', tool_input={'z': index, 'a': 'content'},
                      agent_id='child' if index % 2 else None)
        for index, event in enumerate(claude_hooks.TURN_EVENTS):
            self.feed(event, now=200 + index)
        self.feed('Stop', now=300, agent_id='child')
        self.feed('UserPromptSubmit', now=180)
        resolved, turn_at, seen_at = claude_hooks.prompt_resolution(self.config)
        self.assertEqual(turn_at, 204)
        self.assertEqual(seen_at, 300)
        self.assertEqual([item['at'] for item in resolved], list(range(101, 133)))
        self.assertEqual(resolved[0], dict(tool='Bash', agent='child', at=101,
                         digest=hashlib.sha256(b'{"a":"content","z":1}').hexdigest()))
        self.assertEqual(set(resolved[0]), {'tool', 'agent', 'at', 'digest'})
        (self.cache / 'hooks' / 'abc123.json').write_text('{"session_id":"wrong"}')
        self.assertEqual(claude_hooks.prompt_resolution(self.config), ((), float('-inf'), None))

    def test_every_claude_event_updates_seen_at_even_when_it_returns_early(self):
        target = self.cache / 'hooks' / 'abc123.json'
        for index, event in enumerate(claude_hooks.EVENTS, 100):
            with self.subTest(event=event):
                self.feed(event, index, agent_id='child')
                self.assertEqual(json.loads(target.read_text())['seen_at'], index)
        self.feed('Notification', 90)
        self.assertEqual(json.loads(target.read_text())['seen_at'], index)
        self.feed('SessionEnd', index + 1)
        self.assertEqual(json.loads(target.read_text())['seen_at'], index + 1)
        self.assertEqual(claude_hooks.prompt_resolution(self.config), ([], index + 1, None))
        claude_hooks.capture(dict(session_id='codex-123', hook_event_name='PreToolUse'), index, agent='codex')
        self.assertNotIn('seen_at', json.loads((target.parent / 'codex-123.json').read_text()))

    # Hook process start ticks. LINEAGE_FRESH seconds at 100 ticks per second is 500 ticks.
    NOW_TICKS = 1_000_000

    def fake_proc(self, processes, parent):
        """A /proc tree: {pid: (parent pid, start ticks)}, plus 'self' for the hook process under `parent`."""
        root = Path(tempfile.mkdtemp(dir=self.temp.name))
        for pid, (ppid, started) in {**processes, 'self': (parent, self.NOW_TICKS)}.items():
            fields = ['S', str(ppid)] + ['0'] * 17 + [str(started)] + ['0'] * 5
            (root / str(pid)).mkdir()
            (root / str(pid) / 'stat').write_text(f'{pid} (a) b) {" ".join(fields)}\n')  # a name may hold ')'
        return root

    def capture_in(self, processes, parent, event, at, agent='claude', session='abc123'):
        root = self.fake_proc(processes, parent)
        with patch.object(claude_hooks, 'PROC', root), patch.object(os, 'getppid', return_value=parent), \
                patch.object(os, 'sysconf', return_value=100), patch.object(sys, 'platform', 'linux'):
            claude_hooks.capture(dict(session_id=session, hook_event_name=event), at, agent=agent)
        return json.loads((self.cache / 'hooks' / (session + '.json')).read_text())

    # A tab's agent (42) started a helper agent (43) through a shell (44). Both are long-lived.
    TREE = {44: (42, 600_000), 43: (44, 700_000), 42: (1, 500_000)}
    CHAIN = [[43, '700000'], [44, '600000'], [42, '500000']]

    def test_capture_keeps_one_chain_when_each_hook_runs_in_a_new_wrapper(self):
        # Claude Code starts every hook through a new `/bin/sh -c`. A commit row at 100.5 must still find the chain
        # after many more events.
        for index, (event, at) in enumerate([('SessionStart', 100), ('PreToolUse', 100.4)]
                                            + [(event, 101 + step) for step in range(12)
                                               for event in ('PostToolUse', 'PreToolUse')]):
            wrapper = 5000 + index
            state = self.capture_in({**self.TREE, wrapper: (43, self.NOW_TICKS - 2)}, wrapper, event, at)
        self.assertEqual(state['lineage'], [{'at': 100, 'chain': self.CHAIN}])

    def test_codex_hook_under_its_agent_records_the_same_chain(self):
        # Codex runs a hook directly under the codex process, which started long before the hook.
        for event, at in (('SessionStart', 100), ('PreToolUse', 101), ('Stop', 102)):
            state = self.capture_in(self.TREE, 43, event, at, agent='codex', session='codex-1')
        self.assertEqual(state['lineage'], [{'at': 100, 'chain': self.CHAIN}])

    def test_wrappers_started_with_a_new_agent_count_once_it_is_old(self):
        # A helper that started 1 s before its first hook is left out with its wrapper; later hooks include it.
        young = {**self.TREE, 43: (44, self.NOW_TICKS - 100)}
        self.capture_in({**young, 5000: (43, self.NOW_TICKS)}, 5000, 'SessionStart', 100)
        state = self.capture_in({**self.TREE, 5001: (43, self.NOW_TICKS)}, 5001, 'PreToolUse', 110)
        self.assertEqual(state['lineage'], [{'at': 100, 'chain': self.CHAIN[1:]}, {'at': 110, 'chain': self.CHAIN}])

    def test_capture_bounds_lineage_walk_and_history_and_replaces_malformed_history(self):
        target = self.cache / 'hooks/abc123.json'
        target.parent.mkdir()
        target.write_text(json.dumps({'session_id': 'abc123', 'lineage': [{'chain': 'broken'}]}))
        deep = {pid: (pid - 1, 10_000 + pid) for pid in range(2, 61)}
        for at in range(100, 110):
            # The session moves to another long-lived parent each time: a real change of lineage.
            state = self.capture_in({**deep, 60: (59, 20_000 + at)}, 60, 'Stop', at)
            if at == 100:
                self.assertEqual(len(state['lineage'][0]['chain']), claude_hooks.LINEAGE_DEPTH)
        self.assertEqual([item['at'] for item in state['lineage']], list(range(102, 110)))
        self.assertEqual(state['lineage'][-1]['chain'][:2], [[60, '20109'], [59, '10059']])

    def test_capture_keeps_writing_state_when_lineage_walk_fails(self):
        target = self.cache / 'hooks/abc123.json'
        with patch.object(claude_hooks, 'PROC', Path(self.temp.name) / 'missing'):
            self.feed('UserPromptSubmit')
        state = json.loads(target.read_text())
        self.assertNotIn('lineage', state)
        self.assertTrue(state['busy'])
        # 42's parent 41 has no stat file: the pairs read before the failure stay.
        state = self.capture_in({43: (42, 700_000), 42: (41, 500_000)}, 43, 'Stop', 101)
        self.assertEqual(state['lineage'], [{'at': 101, 'chain': [[43, '700000'], [42, '500000']]}])
        self.assertFalse(state['busy'])

    def test_capture_on_macos_records_no_lineage_and_still_writes_state(self):
        # B570 limit: macOS has no /proc. A review there binds as before this change.
        with patch.object(sys, 'platform', 'darwin'), patch.object(claude_hooks, 'PROC', Path(self.temp.name) / 'missing'):
            self.feed('UserPromptSubmit')
        state = json.loads((self.cache / 'hooks/abc123.json').read_text())
        self.assertNotIn('lineage', state)
        self.assertTrue(state['busy'])

    def test_real_process_lineage_matches_procinfo(self):
        # The direct /proc read gives the same start token that tab entries carry (procinfo.start_ticks).
        if not Path('/proc/self/stat').exists():
            self.skipTest('no /proc')
        with patch.object(claude_hooks, 'LINEAGE_FRESH', 0):
            chain = claude_hooks.process_lineage()
        self.assertTrue(chain)
        for pid, started in chain:
            self.assertEqual(started, procinfo.start_ticks(pid))

    def test_turn_tool_and_mode_contract(self):
        self.screen.update(spinner=None, running=None)
        self.feed('UserPromptSubmit', permission_mode='acceptEdits', effort={'level': 'xhigh'})
        self.feed('PreToolUse', 101, tool_name='Bash', tool_use_id='tool-1', tool_input={'command': 'npm test'})
        result = self.read()
        self.assertEqual(set(result), set(self.screen))
        self.assertEqual(footer.mode_key(result['mode']), 'accept')
        self.assertEqual(result['effort'], 'xhigh')
        self.assertEqual(result['spinner'], {'verb': 'Working…', 'detail': '10s'})
        self.assertEqual(result['running'], {'title': 'Bash', 'command': 'npm test', 'elapsed': '9s'})
        self.assertEqual(result['suggestion'], self.screen['suggestion'])
        self.feed('PostToolUse', 111, tool_name='Bash', tool_use_id='tool-1')
        self.assertIsNone(self.read(112)['running'])
        self.assertIsNotNone(self.read(112)['spinner'])
        self.feed('Stop', 113)
        self.assertIsNone(self.read(114)['spinner'])

    def test_busy_hook_keeps_screen_spinner(self):
        self.screen['spinner'] = {'verb': 'Misting…', 'detail': '1m 8s · ↓ 3.1k tokens'}
        self.feed('UserPromptSubmit')
        self.assertEqual(self.read()['spinner'], self.screen['spinner'])

    def test_idle_hook_clears_screen_spinner(self):
        self.feed('Stop')
        self.assertIsNone(self.read()['spinner'])

    def test_tool_description_becomes_running_title(self):
        self.screen['running'] = None
        for tool_name in ('Bash', 'Agent'):
            with self.subTest(tool_name=tool_name):
                self.feed('PreToolUse', tool_name=tool_name, tool_use_id='one',
                          tool_input={'command': 'ls', 'description': '  List\nfiles  '})
                stored = json.loads((self.cache / 'hooks/abc123.json').read_text())
                self.assertEqual(stored['tools']['one']['description'], 'List files')
                self.assertEqual(self.read()['running'],
                                 {'title': 'List files', 'command': 'ls', 'elapsed': '10s'})

    def test_tool_without_description_uses_tool_name(self):
        self.screen['running'] = None
        self.feed('PreToolUse', tool_name='Bash', tool_use_id='one', tool_input={'command': 'ls'})
        stored = json.loads((self.cache / 'hooks/abc123.json').read_text())
        self.assertEqual(stored['tools']['one']['description'], '')
        self.assertEqual(self.read()['running'], {'title': 'Bash', 'command': 'ls', 'elapsed': '10s'})

    def test_screen_running_title_wins_but_hook_command_and_elapsed_remain(self):
        self.screen['running'] = {'title': 'Exact terminal text', 'command': 'screen command', 'elapsed': '99s'}
        self.feed('PreToolUse', tool_name='Bash', tool_input={'command': 'ls', 'description': 'List files'})
        self.assertEqual(self.read()['running'],
                         {'title': 'Exact terminal text', 'command': 'ls', 'elapsed': '10s'})

    def test_empty_screen_title_falls_back_to_hook_description(self):
        self.screen['running']['title'] = ''
        self.feed('PreToolUse', tool_name='Agent', tool_input={'description': 'Find files'})
        self.assertEqual(self.read()['running'],
                         {'title': 'Find files', 'command': 'Find files', 'elapsed': '10s'})

    def test_old_tool_state_without_description_uses_tool_name(self):
        self.screen['running'] = None
        self.feed('PreToolUse', tool_name='Bash', tool_use_id='one', tool_input={'command': 'ls'})
        target = self.cache / 'hooks/abc123.json'
        state = json.loads(target.read_text())
        del state['tools']['one']['description']
        target.write_text(json.dumps(state))
        self.assertEqual(self.read()['running'], {'title': 'Bash', 'command': 'ls', 'elapsed': '10s'})

    def test_failures_waiting_and_idle(self):
        self.feed('UserPromptSubmit')
        self.feed('PreToolUse', 101, tool_name='Read', tool_use_id='one', tool_input={'file_path': '/example/file'})
        self.feed('PermissionRequest', 102, tool_name='Read')
        self.assertIsNone(self.read()['spinner'])
        self.assertIsNone(self.read()['running'])
        self.feed('PermissionDenied', 103, tool_name='Read')
        self.assertIsNotNone(self.read()['spinner'])
        self.assertIsNone(self.read()['running'])
        self.feed('Notification', 104, notification_type='permission_prompt')
        self.assertIsNone(self.read()['spinner'])
        self.feed('PostToolUseFailure', 105, tool_name='Read', tool_use_id='one')
        self.assertIsNotNone(self.read()['spinner'])
        self.feed('StopFailure', 106, error='rate_limit')
        self.assertIsNone(self.read()['spinner'])
        self.feed('UserPromptSubmit', 107)
        self.feed('Notification', 108, notification_type='idle_prompt')
        self.assertIsNone(self.read()['spinner'])

    def test_denied_block_facts_preserve_existing_notice(self):
        self.feed('UserPromptSubmit', 100)
        self.feed('PermissionDenied', 101, tool_name='Bash',
                  tool_input={'command': 'curl x', 'description': 'Fetch page'},
                  reason='Auto mode: [Bot Check Circumvention]')
        result = self.read()
        self.assertEqual(result['blocked'], {
            'tool': 'Bash', 'description': 'Fetch page', 'command': 'curl x',
            'reason': 'Bot Check Circumvention', 'at': 101})
        self.assertEqual(result['notices'], [
            'Bash(curl x) blocked by auto mode · /permissions · Auto mode: '
            'Auto mode: [Bot Check Circumvention]'])
        state = json.loads((self.cache / 'hooks/abc123.json').read_text())
        self.assertEqual(state['denied']['description'], 'Fetch page')
        self.assertEqual(state['denied']['command'], 'curl x')
        self.assertNotIn('blocked', self.read(101 + claude_hooks.TURN_MAX_AGE + 1))
        self.feed('UserPromptSubmit', 111)
        self.assertNotIn('blocked', self.read(112))

    def test_old_denied_state_defaults_missing_block_facts_to_empty(self):
        self.feed('PermissionDenied', tool_name='Read', tool_input={'file_path': '/example/file'},
                  reason='[File access]')
        target = self.cache / 'hooks/abc123.json'
        state = json.loads(target.read_text())
        state['denied'].pop('description', None)
        state['denied'].pop('command', None)
        target.write_text(json.dumps(state))
        self.assertEqual(self.read()['blocked'], {
            'tool': 'Read', 'description': '', 'command': '', 'reason': 'File access', 'at': 100})

    def test_block_command_fallbacks_and_short_limit(self):
        for tool, command in [({'command': 'curl x', 'url': 'https://example.test'}, 'curl x'),
                              ({'url': 'https://example.test', 'file_path': '/example/file'}, 'https://example.test'),
                              ({'file_path': '/example/file'}, '/example/file'), ({}, ''),
                              ({'command': 'x' * 200}, 'x' * 160)]:
            with self.subTest(tool=tool):
                self.feed('PermissionDenied', tool_name='Tool', tool_input=tool, reason='Auto mode: [Rule]')
                blocked = self.read()['blocked']
                self.assertEqual(blocked['command'], command)
                self.assertEqual(blocked['description'], '')
                self.assertEqual(blocked['reason'], 'Rule')

    def test_subagent_does_not_change_main_context_or_end_turn(self):
        self.feed('UserPromptSubmit', permission_mode='plan', effort={'level': 'high'})
        self.feed('SubagentStart', 101, agent_id='agent-one', agent_type='Explore')
        self.feed('PreToolUse', 102, agent_id='agent-one', permission_mode='bypassPermissions', effort={'level': 'low'}, tool_name='Bash')
        self.assertEqual(self.read()['effort'], 'high')
        self.assertEqual(footer.mode_key(self.read()['mode']), 'plan')
        self.assertEqual(self.read()['agents'], [{'name': 'Explore', 'task': '', 'detail': '9s', 'main': False}])
        self.feed('Stop', 103)
        self.assertEqual(len(self.read()['agents']), 1)
        self.feed('SubagentStop', 102, agent_id='agent-one')  # async removal may arrive after the parent's Stop
        self.assertEqual(self.read()['agents'], [])
        self.feed('UserPromptSubmit', 105)
        self.feed('Stop', 106, agent_id='agent-two')
        self.assertIsNotNone(self.read()['spinner'])

    def test_overlapping_tools_complete_by_identity(self):
        self.screen['running'] = None
        self.feed('PreToolUse', tool_name='Bash', tool_use_id='one')
        self.feed('PreToolUse', 101, tool_name='Read', tool_use_id='two')
        self.feed('PostToolUse', 102, tool_use_id='one')
        self.assertEqual(self.read()['running']['title'], 'Read')
        self.feed('PostToolUseFailure', 103, tool_use_id='two')
        self.assertIsNone(self.read()['running'])

    def test_stop_captures_tasks_and_crons_with_short_labels(self):
        tasks = [
            {'id': 's1', 'type': 'shell', 'status': 'running', 'description': 'Watch logs', 'command': 'tail -f logs'},
            {'id': 's2', 'type': 'shell', 'status': 'running', 'command': 'npm test'},
            {'id': 'm1', 'type': 'monitor', 'status': 'running', 'server': 'build', 'tool': 'watch'},
            {'id': 'a1', 'type': 'subagent', 'status': 'running', 'agent_type': 'Explore'},
            {'id': 'w1', 'type': 'workflow', 'name': 'Build'},
        ]
        crons = [{'id': 'c1', 'schedule': '* * * * *', 'recurring': False, 'prompt': 'Check build'}]
        self.feed('Stop', background_tasks=tasks, session_crons=crons)
        stored = json.loads((self.cache / 'hooks/abc123.json').read_text())
        self.assertEqual(stored['session_crons'], crons)
        for task in tasks:
            self.assertEqual(stored['background_tasks'][task['id']], dict(task, started=100))
        result = self.read()
        self.assertEqual(result['tasks'], ['2 shells', '1 monitor', '1 agent', '1 workflow'])
        self.assertEqual(result['task_details'][0], dict(tasks[0], started=100))
        self.assertEqual(result['task_details'][2], {'id': 'm1', 'type': 'monitor', 'status': 'running', 'started': 100})
        self.assertEqual(self.screen['tasks'], [])

    def test_stop_empty_list_clears_tasks_and_missing_list_preserves_them(self):
        self.screen['tasks'] = ['2 shells']
        self.feed('Stop', background_tasks=[{'id': 'one', 'type': 'shell'}], session_crons=[{'id': 'cron'}])
        self.feed('StopFailure', 101)
        self.assertEqual(self.read()['tasks'], ['1 shell'])
        self.feed('Stop', 102, background_tasks=[], session_crons=[])
        self.assertEqual(self.read()['tasks'], [])
        self.assertEqual(self.read()['task_details'], [])
        self.assertEqual(json.loads((self.cache / 'hooks/abc123.json').read_text())['session_crons'], [])
        self.feed('SessionStart', 103)
        self.assertEqual(self.read()['tasks'], self.screen['tasks'])
        self.assertNotIn('task_details', self.read())

    def test_compact_keeps_claude_turn_and_background_state(self):
        self.feed('Stop', 99, background_tasks=[{'id': 'shell', 'type': 'shell'}],
                  session_crons=[{'id': 'cron'}])
        self.feed('UserPromptSubmit')
        self.feed('PreToolUse', 101, tool_name='Bash', tool_use_id='one')
        self.feed('PostToolUse', 102, tool_use_id='one')
        self.feed('SubagentStart', 103, agent_id='child')
        self.feed('PreToolUse', 104, tool_name='Read', tool_use_id='two')
        self.feed('PermissionRequest', 105, tool_name='Read')
        before = claude_hooks.read_state(self.config['thread'])

        self.feed('SessionStart', 106, source='compact')
        after = claude_hooks.read_state(self.config['thread'])
        self.assertTrue(after['busy'])
        self.assertTrue(after['waiting'])
        for field in ('tools', 'agents', 'started', 'background_tasks', 'session_crons', 'tasks_at'):
            self.assertEqual(after[field], before[field], field)

    def test_background_shell_start_is_replaced_and_keeps_elapsed_origin(self):
        command = 'printf "line one\\nline two" ' + 'x' * 300
        self.feed('PreToolUse', tool_name='Bash', tool_use_id='one',
                  tool_input={'run_in_background': True, 'command': command, 'description': 'Watch build'})
        self.feed('PostToolUse', 101, tool_use_id='one')
        detail = self.read()['task_details'][0]
        self.assertEqual(detail, {'id': 'pending:one', 'type': 'shell', 'status': 'running',
                                  'command': command, 'description': 'Watch build', 'started': 100})
        self.feed('Stop', 102, background_tasks=[{'id': 'real-one', 'type': 'shell', 'command': command, 'status': 'running'}])
        self.assertEqual(self.read()['task_details'], [{'id': 'real-one', 'type': 'shell', 'command': command,
                                                       'status': 'running', 'started': 100}])
        self.feed('Stop', 103, background_tasks=[])
        self.assertEqual(self.read()['task_details'], [])

    def test_only_explicit_background_bash_is_captured(self):
        for tool, background in [('Bash', False), ('Bash', 'true'), ('Read', True)]:
            self.feed('PreToolUse', tool_name=tool, tool_input={'run_in_background': background})
            self.assertNotIn('task_details', self.read())

    def test_subagent_snapshot_is_parent_scoped_and_ordered(self):
        self.feed('UserPromptSubmit')
        self.feed('PreToolUse', 101, agent_id='one', tool_name='Bash', tool_use_id='bg',
                  tool_input={'run_in_background': True, 'command': 'npm test'})
        self.assertEqual(self.read()['tasks'], ['1 shell'])
        self.feed('SubagentStop', 102, agent_id='one', background_tasks=[{'id': 'm', 'type': 'monitor'}], session_crons=[])
        self.assertEqual(self.read()['tasks'], ['1 monitor'])
        self.assertIsNotNone(self.read()['spinner'])
        self.feed('StopFailure', 103, background_tasks=[], session_crons=[])
        self.feed('SubagentStop', 102, agent_id='two', background_tasks=[{'id': 'old', 'type': 'shell'}])
        self.assertEqual(self.read()['task_details'], [])

    def test_old_task_data_falls_back_but_next_prompt_keeps_it(self):
        self.screen['tasks'] = ['2 shells']
        self.feed('Stop', background_tasks=[{'id': 'one', 'type': 'monitor'}])
        self.assertEqual(self.read()['tasks'], ['1 monitor'])
        self.feed('PostModelSwitch', 1900, effort={'level': 'max'})
        self.assertEqual(self.read(1901)['tasks'], self.screen['tasks'])
        self.assertNotIn('task_details', self.read(1901))
        self.transcript.write_text(json.dumps({'type': 'user', 'timestamp': '1970-01-01T00:01:45Z',
                                               'message': {'content': 'Next prompt'}}) + '\n')
        # The Stop list stays true during the next turn, until the next Stop.
        self.assertEqual(self.read()['tasks'], ['1 monitor'])

    def test_freshness_and_non_claude_fallback(self):
        self.assertEqual(self.read(), self.screen)
        self.feed('UserPromptSubmit')
        self.assertEqual(self.read(1901), self.screen)
        self.assertEqual(self.read(99), self.screen)
        self.assertEqual(claude_hooks.overlay(dict(self.config, agent='codex'), self.screen, 110), self.screen)
        self.assertEqual(claude_hooks.overlay(dict(self.config, thread='other'), self.screen, 110), self.screen)
        self.feed('SessionEnd', 105)
        self.assertEqual(self.read(), self.screen)
        self.feed('SessionStart', 106)
        self.assertIsNone(self.read()['spinner'])

    def test_newer_transcript_invalidates_missing_hooks_but_not_streaming(self):
        self.screen['running'] = None
        self.feed('UserPromptSubmit', permission_mode='acceptEdits', effort={'level': 'max'})
        self.feed('PreToolUse', 101, tool_name='Bash', tool_use_id='one')
        record = {'type': 'assistant', 'timestamp': '1970-01-01T00:01:45Z',
                  'message': {'role': 'assistant', 'content': [], 'stop_reason': 'tool_use'}}
        self.transcript.write_text(json.dumps(record) + '\n')
        self.assertEqual(self.read(3700)['running']['title'], 'Bash')
        record['message']['stop_reason'] = 'end_turn'
        self.transcript.write_text(json.dumps(record) + '\n')
        result = self.read(3700)
        self.assertEqual(result['spinner'], self.screen['spinner'])
        self.assertEqual(result['running'], self.screen['running'])
        self.assertEqual(footer.mode_key(result['mode']), 'accept')
        self.assertEqual(result['effort'], 'max')
        record.update(type='user', message={'role': 'user', 'content': 'next prompt'})
        self.transcript.write_text(json.dumps(record) + '\n')
        self.assertEqual(self.read(3700)['running'], self.screen['running'])

    def test_compact_summary_does_not_invalidate_the_running_turn(self):
        for flag in ('isCompactSummary', 'isAutoCompactSummary'):
            for origin in ('human', 'task_notification'):
                with self.subTest(flag=flag, turnOrigin=origin):
                    self.screen['running'] = None
                    self.feed('UserPromptSubmit')
                    self.feed('PreToolUse', 101, tool_name='Bash', tool_use_id='one')
                    summary = {'type': 'user', flag: True, 'isVisibleInTranscriptOnly': True, 'turnOrigin': origin,
                               'timestamp': '1970-01-01T00:01:45Z',
                               'message': {'role': 'user', 'content': 'This session is being continued.'}}
                    self.transcript.write_text(json.dumps(summary) + '\n')
                    self.assertEqual(self.read(3700)['running']['title'], 'Bash')

    def test_delayed_settings_cannot_revive_or_overwrite_newer_state(self):
        self.feed('UserPromptSubmit', permission_mode='plan')
        self.feed('Stop', 102, permission_mode='auto')
        self.feed('PostModelSwitch', 101, permission_mode='default', effort={'level': 'low'})
        self.assertEqual(footer.mode_key(self.read()['mode']), 'auto')
        self.assertIsNone(self.read()['spinner'])
        self.feed('PostModelSwitch', 109, effort={'level': 'max'})
        self.assertEqual(self.read()['effort'], 'max')
        result = self.read(1903)  # settings never refresh lifecycle age
        self.assertEqual(result['spinner'], self.screen['spinner'])
        self.assertEqual(result['effort'], 'max')
        self.feed('UserPromptSubmit', 100)
        self.assertIsNone(self.read()['spinner'])

    def test_effort_observations_are_ordered_independently_of_other_hooks(self):
        self.feed('Stop', 100, effort={'level': 'medium'})
        metrics = {'effort': {'level': 'xhigh'}, 'reported_at': 105}
        self.feed('PermissionRequest', 110)
        self.assertEqual(claude_hooks.overlay(self.config, self.screen, 110, metrics=metrics)['effort'], 'xhigh')
        self.feed('PreToolUse', 111, effort={'level': 'unknown'})
        self.assertEqual(claude_hooks.overlay(self.config, self.screen, 112, metrics=metrics)['effort'], 'xhigh')

        self.feed('PostModelSwitch', 109, effort={'level': 'max'})
        self.feed('PostModelSwitch', 108, effort={'level': 'low'})
        self.assertEqual(claude_hooks.overlay(self.config, self.screen, 112, metrics=metrics)['effort'], 'max')
        state = json.loads((self.cache / 'hooks/abc123.json').read_text())
        self.assertEqual(state['effort_at'], 109)

    def test_status_line_wins_over_legacy_effort_without_its_own_date(self):
        state = {'effort': 'medium', 'settings_at': 110, 'reported_at': 110}
        metrics = {'effort': {'level': 'xhigh'}, 'reported_at': 105}
        self.assertEqual(claude_hooks.with_effort(self.screen, metrics, state)['effort'], 'xhigh')
        self.assertEqual(claude_hooks.with_effort(self.screen, {}, state)['effort'], 'medium')

    def test_idle_settings_have_no_age_limit_but_require_live_identity(self):
        self.feed('Stop', permission_mode='acceptEdits', effort={'level': 'high'})
        result = self.read(86500)
        self.assertEqual(footer.mode_key(result['mode']), 'accept')
        self.assertEqual(result['effort'], 'high')
        self.assertEqual(result['spinner'], self.screen['spinner'])
        self.assertEqual(claude_hooks.overlay(dict(self.config, ambiguous=True), self.screen, 86500), self.screen)
        target = self.cache / 'hooks/abc123.json'
        state = json.loads(target.read_text())
        state['session_id'] = 'other'
        target.write_text(json.dumps(state))
        self.assertEqual(self.read(86500), self.screen)
        self.feed('SessionEnd', 102, permission_mode='auto')
        self.assertEqual(self.read(86500), self.screen)

    def test_later_confident_screen_mode_handles_shift_tab_without_a_hook(self):
        self.feed('Stop', permission_mode='acceptEdits', effort={'level': 'max'})
        for read_at in (None, 99, 100):
            result = claude_hooks.overlay(self.config, self.screen, 3700, screen_read_at=read_at)
            self.assertEqual(footer.mode_key(result['mode']), 'accept')
        result = claude_hooks.overlay(self.config, self.screen, 3700, screen_read_at=3699)
        self.assertEqual(result['mode'], self.screen['mode'])
        self.assertEqual(result['effort'], 'max')
        clipped = footer.parse('permission dialog without a footer')
        result = claude_hooks.overlay(self.config, clipped, 3700, screen_read_at=3699)
        self.assertEqual(footer.mode_key(result['mode']), 'accept')
        self.feed('PostModelSwitch', 3700, permission_mode='auto')
        result = claude_hooks.overlay(self.config, self.screen, 3701, screen_read_at=3699)
        self.assertEqual(footer.mode_key(result['mode']), 'auto')

    def test_each_main_event_with_permission_mode_updates_settings(self):
        for event in claude_hooks.EVENTS:
            if event in ('SubagentStart', 'SubagentStop'):
                continue  # subagent context cannot replace parent settings
            state = {}
            claude_hooks.update(state, {'hook_event_name': event, 'permission_mode': 'auto'}, 100)
            self.assertEqual(state['mode'], claude_hooks.MODES['auto'], event)
        self.feed('Stop', permission_mode='plan')
        self.feed('Notification', 102, notification_type='other', permission_mode='acceptEdits')
        self.assertEqual(footer.mode_key(self.read()['mode']), 'accept')
        self.assertIsNone(self.read()['spinner'])

    def test_open_tool_has_no_age_limit_and_post_tool_restores_turn_limit(self):
        self.screen['running'] = None
        self.feed('UserPromptSubmit')
        self.feed('PreToolUse', 101, tool_name='Bash', tool_use_id='one', tool_input={'command': 'test suite'})
        for now in (701, 3701):
            result = self.read(now)
            self.assertIsNotNone(result['spinner'])
            self.assertEqual(result['running']['title'], 'Bash')
            self.assertEqual(result['running']['elapsed'], claude_hooks.elapsed(101, now))
        self.feed('PostToolUse', 3702, tool_use_id='one')
        self.assertIsNone(self.read(3703)['running'])
        self.assertEqual(self.read(5503)['running'], self.screen['running'])

    def test_slow_reply_without_open_tool_has_bounded_freshness(self):
        self.feed('UserPromptSubmit', effort={'level': 'high'})
        for now in (401, 1000, 1900):
            self.assertIsNotNone(self.read(now)['spinner'])
            self.assertIsNone(self.read(now)['running'])
        result = self.read(1901)
        self.assertEqual(result['spinner'], self.screen['spinner'])
        self.assertEqual(result['running'], self.screen['running'])
        self.assertEqual(result['effort'], 'high')

    def test_hook_subagents_replace_screen_agent_rows(self):
        self.screen = footer.parse('─' * 80 + '\n❯\n' + '─' * 80 +
                                   '\n  ● main\n  ◯ general-purpose  Find the bug  47m 3s')
        self.feed('Stop', background_tasks=[{'id': 'a1', 'type': 'subagent', 'status': 'running', 'description': 'Find the bug'}])
        result = self.read()
        self.assertEqual(result['tasks'], ['1 agent'])
        self.assertEqual([row['name'] for row in result['agents']], ['main'])

    def test_screen_agents_survive_empty_hooks_at_any_age(self):
        self.screen = footer.parse('─' * 80 + '\n❯\n' + '─' * 80 +
                                   '\n  ● main\n  ◯ general-purpose  Find the bug  47m 3s')
        self.assertEqual(len(self.screen['agents']), 2)
        self.feed('Stop')
        for now in (110, 401, 3700):
            self.assertEqual(self.read(now)['agents'], self.screen['agents'])
        self.feed('SubagentStart', 101, agent_id='one', agent_type='Explore')
        self.feed('SubagentStart', 102, agent_id='two', agent_type='general-purpose')
        result = self.read(3700)
        self.assertEqual(result['agents'][:2], self.screen['agents'])
        self.assertEqual([row['name'] for row in result['agents']], ['main', 'general-purpose', 'Explore'])
        self.feed('SubagentStop', 103, agent_id='one')
        self.assertEqual(self.read(3700)['agents'], self.screen['agents'])
        self.feed('SubagentStart', 104, agent_id='three', agent_type='Explore')
        self.feed('SubagentStart', 105, agent_id='four', agent_type='Explore')
        self.assertEqual([row['name'] for row in self.read(3700)['agents']],
                         ['main', 'general-purpose', 'Explore', 'Explore'])

    def test_set_mode_keeps_instant_screen_reads(self):
        self.feed('Stop', permission_mode='plan')
        screen = dict(self.screen, mode='⏸ manual mode on', mode_row='⏸ manual mode on')
        presses = []
        def press():
            presses.append('BTab')
            screen['mode'] = screen['mode_row'] = '⏵⏵ accept edits on'
        with patch.object(claude_hooks, 'overlay', side_effect=AssertionError('mode control must read the screen')):
            self.assertEqual(footer.set_mode(lambda: screen, press, 'accept', sleep=lambda _: None), {'mode': 'accept'})
        self.assertEqual(presses, ['BTab'])

    def test_all_modes_match_existing_ui_keys(self):
        for mode, key in [('default', 'default'), ('dontAsk', 'default'), ('acceptEdits', 'accept'),
                          ('plan', 'plan'), ('auto', 'auto'), ('bypassPermissions', 'bypass')]:
            self.feed('UserPromptSubmit', permission_mode=mode)
            self.assertEqual(footer.mode_key(self.read()['mode']), key)

    def test_script_is_quiet_private_and_fail_open(self):
        script = str(Path(claude_hooks.__file__))
        for payload in ['invalid JSON', 'null', '[]', '{"session_id":"../escape","hook_event_name":"Stop"}',
                        json.dumps({'session_id': 'abc123', 'hook_event_name': 'UserPromptSubmit'})]:
            run = subprocess.run([sys.executable, script], input=payload, text=True, capture_output=True)
            self.assertEqual((run.returncode, run.stdout, run.stderr), (0, '', ''))
        target = self.cache / 'hooks/abc123.json'
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(target.parent.glob('*.tmp')), [])
        self.assertIsNotNone(self.read(time.time())['spinner'])
        blocked = self.cache / 'blocked'
        blocked.write_text('not a directory')
        with patch.dict(os.environ, MOBILE_TMUX_CACHE=str(blocked)):
            run = subprocess.run([sys.executable, script], input=json.dumps({'session_id': 'abc123', 'hook_event_name': 'Stop'}),
                                 text=True, capture_output=True)
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, '', ''))
        target.write_text('broken')
        self.assertEqual(self.read(), self.screen)

    def test_shared_browser_context_only_after_session_start_capture(self):
        for event in claude_hooks.EVENTS:
            for enabled in (False, True):
                with self.subTest(event=event, enabled=enabled):
                    env = dict(os.environ, TETHER_CDP_URL='ws://127.0.0.1:1/cdp/x' if enabled else '')
                    payload = {'session_id': 'abc123', 'hook_event_name': event}
                    run = subprocess.run([sys.executable, claude_hooks.__file__], input=json.dumps(payload),
                                         text=True, capture_output=True, env=env)
                    self.assertEqual((run.returncode, run.stderr), (0, ''))
                    if event == 'SessionStart' and enabled:
                        self.assertEqual(len(run.stdout.splitlines()), 1)
                        self.assertEqual(json.loads(run.stdout), {'hookSpecificOutput': {
                            'hookEventName': 'SessionStart', 'additionalContext': note()}})
                        state = json.loads((self.cache / 'hooks/abc123.json').read_text())
                        self.assertFalse(state['busy'])
                    else:
                        self.assertEqual(run.stdout, '')

    def test_shared_browser_hook_errors_are_quiet(self):
        blocked = self.cache / 'blocked'
        blocked.write_text('not a directory')
        for payload in ('invalid JSON', 'null', '[]',
                        '{"session_id":"../bad","hook_event_name":"SessionStart"}',
                        '{"session_id":"abc123","hook_event_name":"SessionStart"}'):
            run = subprocess.run([sys.executable, claude_hooks.__file__], input=payload, text=True, capture_output=True,
                                 env=dict(os.environ, TETHER_CDP_URL='ws://127.0.0.1:1/cdp/x',
                                          MOBILE_TMUX_CACHE=str(blocked)))
            self.assertEqual((run.returncode, run.stdout, run.stderr), (0, '', ''))

    def test_footer_endpoint_uses_hook_script_samples(self):
        handler = server.Handler.__new__(server.Handler)
        handler.path = '/mobile/api/footer?session=%25test'
        results = []
        handler.deny = lambda: False
        handler.respond = lambda status, data: results.append((status, data))
        def request():
            with patch.object(server, 'choose', return_value=self.config), patch.object(server, 'capture', return_value=''):
                handler.do_GET()
            self.assertEqual(results[-1][0], 200)
            return results[-1][1]
        def sample(event, **extra):
            # No time limit: on a busy host the process start alone can take seconds (B1800).
            payload = dict(session_id='abc123', transcript_path=str(self.transcript), cwd='/example/project',
                           permission_mode='default', hook_event_name=event, **extra)
            run = subprocess.run([sys.executable, claude_hooks.__file__], input=json.dumps(payload),
                                 text=True, capture_output=True)
            self.assertEqual((run.returncode, run.stdout, run.stderr), (0, '', ''))
        self.assertIsNone(request()['spinner'])
        sample('UserPromptSubmit', prompt='Write a factorial function')
        self.assertIsNotNone(request()['spinner'])
        sample('PreToolUse', tool_name='Bash', tool_use_id='tool-1', tool_input={'command': 'npm test'}, effort={'level': 'high'})
        self.assertEqual(request()['running']['command'], 'npm test')
        self.assertEqual(request()['effort'], 'high')
        sample('PermissionRequest', tool_name='Bash', tool_input={'command': 'npm test'})
        self.assertIsNone(request()['spinner'])
        sample('PostToolUse', tool_name='Bash', tool_use_id='tool-1', tool_input={'command': 'npm test'}, tool_response={'success': True})
        self.assertIsNotNone(request()['spinner'])
        self.assertIsNone(request()['running'])
        sample('Stop', stop_hook_active=False, last_assistant_message='Done')
        self.assertIsNone(request()['spinner'])


    def test_footer_endpoint_dates_capture_before_overlay(self):
        self.feed('Stop', permission_mode='acceptEdits')
        handler = server.Handler.__new__(server.Handler)
        handler.path = '/mobile/api/footer?session=%25test'
        results = []
        handler.deny = lambda: False
        handler.respond = lambda status, data: results.append((status, data))
        screen = '─' * 80 + '\n❯\n' + '─' * 80 + '\n⏸ plan mode on'
        for captured, expected in ((99, 'accept'), (109, 'plan')):
            with patch.object(server, 'choose', return_value=self.config), patch.object(server, 'capture', return_value=screen), \
                    own_time(server, time=Mock(side_effect=[captured, 110])):
                handler.do_GET()
            self.assertEqual(results[-1][0], 200)
            self.assertEqual(footer.mode_key(results[-1][1]['mode']), expected)

    def test_footer_shares_one_status_line_read_for_model_and_latest_effort(self):
        handler = server.Handler.__new__(server.Handler)
        handler.path = '/mobile/api/footer?session=%25test'
        handler.deny = lambda: False
        handler.respond = Mock()
        screen = '  ◕ high · /effort\n' + '─' * 80 + '\n❯\n' + '─' * 80
        self.screen = footer.parse(screen)
        self.assertEqual(self.screen['effort'], 'high')
        metrics_file = self.cache / 'abc123.json'
        for hook_level, reported, effort, expected in (
                (None, 105, {'level': 'low'}, 'low'),
                (None, 105, 'high', 'high'),
                ('medium', 105, {'level': 'xhigh'}, 'xhigh'),
                ('medium', 95, {'level': 'max'}, 'medium'),
                ('medium', 100, {'level': 'low'}, 'medium'),
                ('medium', 105, {'level': ['high']}, 'medium'),
                ('medium', '105', {'level': 'xhigh'}, 'medium')):
            with self.subTest(hook=hook_level, reported=reported, effort=effort):
                if hook_level is not None:
                    self.feed('Stop', effort={'level': hook_level})
                metrics_file.write_text(json.dumps({
                    'model': {'display_name': 'Opus'}, 'effort': effort, 'reported_at': reported}))
                read_text = Path.read_text
                with patch.object(server, 'choose', return_value=self.config), \
                        patch.object(server, 'capture', return_value=screen), \
                        patch.object(server.agents, 'METRICS', self.cache), \
                        patch.object(Path, 'read_text', autospec=True, side_effect=read_text) as read:
                    handler.do_GET()
                status, result = handler.respond.call_args.args
                self.assertEqual((status, result['model'], result['effort']), (200, 'Opus', expected))
                self.assertEqual(sum(call.args[0] == metrics_file for call in read.call_args_list), 1)


if __name__ == '__main__':
    unittest.main()

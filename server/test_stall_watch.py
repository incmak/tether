"""Unit tests for server/stall_watch.py."""
import unittest_isolated  # noqa: F401
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import factory
import stall_watch


def tool(name, title='', *, error=False, done=True, at='2026-12-26T00:00:00Z'):
    return {'name': name, 'title': title, 'at': at, 'error': error, 'done': done}


def working_entry(pane_id='%1', agent='claude', thread='t1', **extra):
    entry = {'id': pane_id, 'agent': agent, 'thread': thread}
    entry.update(extra)
    return entry


class ToolLoopTests(unittest.TestCase):
    def observe_tools(self, tools, entry=None, **kwargs):
        watch = stall_watch.StallWatch()
        entry = entry or working_entry()
        with mock.patch.object(factory, 'recent_tools', return_value=tools):
            return watch.observe([entry], lambda _e: {'state': 'Working'}, {}, now=10.0, wall_now=1000.0, **kwargs)

    def test_triggers_on_four_failing_calls_of_same_tool(self):
        tools = [
            tool('Bash', 'cmd 1', error=True, at='t1'),
            tool('Bash', 'cmd 2', error=True, at='t2'),
            tool('Bash', 'cmd 3', error=True, at='t3'),
            tool('Bash', 'cmd 4', error=True, at='t4'),
        ]
        alerts = self.observe_tools(tools)
        self.assertEqual(alerts['%1']['kind'], 'tool_loop')
        self.assertEqual(alerts['%1']['tool'], 'Bash')
        self.assertEqual(alerts['%1']['count'], 4)
        self.assertEqual(alerts['%1']['since'], 't1')
        self.assertIn('4× Bash', alerts['%1']['label'])

    def test_triggers_on_three_same_normalized_name_and_title(self):
        tools = [
            tool('Bash', 'pytest  -q', error=True, at='a1'),
            tool('bash', ' pytest -q ', error=True, at='a2'),
            tool('Read', 'other.py', error=True, at='a3'),
            tool('BASH', 'pytest\t-q', error=True, at='a4'),
        ]
        alerts = self.observe_tools(tools)
        self.assertEqual(alerts['%1']['kind'], 'tool_loop')
        self.assertEqual(alerts['%1']['count'], 3)
        self.assertEqual(alerts['%1']['since'], 'a1')

    def test_resets_after_successful_progress_tool(self):
        for progress in ('Edit', 'Write', 'MultiEdit', 'apply_patch', 'write_to_file', 'replace_file_content', 'multi_replace_file_content'):
            with self.subTest(progress=progress):
                tools = [
                    tool('Bash', 'x', error=True),
                    tool('Bash', 'x', error=True),
                    tool(progress, 'file.py', error=False),
                    tool('Bash', 'x', error=True),
                    tool('Bash', 'x', error=True),
                    tool('Bash', 'x', error=True),
                ]
                self.assertEqual(self.observe_tools(tools), {})

    def test_mixed_non_error_tool_prevents_trigger(self):
        tools = [
            tool('Bash', 'x', error=True),
            tool('Bash', 'x', error=True),
            tool('Read', 'a.py', error=False),
            tool('Bash', 'x', error=True),
            tool('Bash', 'x', error=True),
        ]
        self.assertEqual(self.observe_tools(tools), {})

    def test_ignores_incomplete_tool_calls(self):
        tools = [
            tool('Bash', 'x', error=True, done=True),
            tool('Bash', 'x', error=True, done=True),
            tool('Bash', 'x', error=True, done=True),
            tool('Bash', 'x', error=True, done=False),
        ]
        self.assertEqual(self.observe_tools(tools), {})


class SilentWorkingTests(unittest.TestCase):
    def setUp(self):
        self.watch = stall_watch.StallWatch(silent_seconds=900)
        self.tools_patch = mock.patch.object(factory, 'recent_tools', return_value=[])
        self.tools_patch.start()
        self.addCleanup(self.tools_patch.stop)

    def test_triggers_without_transcript_after_silent_seconds(self):
        entry = working_entry()
        self.assertEqual(self.watch.observe([entry], lambda _e: {'state': 'Working'}, {}, now=100.0, wall_now=5000.0), {})
        alerts = self.watch.observe([entry], lambda _e: {'state': 'Working'}, {}, now=1000.0, wall_now=5900.0)
        self.assertEqual(alerts['%1']['kind'], 'silent_working')
        self.assertEqual(alerts['%1']['label'], 'Silent 15m')
        self.assertEqual(alerts['%1']['quiet_seconds'], 900)
        self.assertEqual(alerts['%1']['since'], 5000)

    def test_transcript_mtime_gates_silent_working(self):
        with tempfile.TemporaryDirectory() as folder:
            transcript = Path(folder) / 'chat.jsonl'
            transcript.write_text('{}\n')
            os.utime(transcript, (4000, 4000))
            entry = working_entry(transcript=str(transcript))
            self.watch.observe([entry], lambda _e: {'state': 'Working'}, {}, now=0.0, wall_now=4000.0)
            # Transcript updated recently -> not silent yet.
            os.utime(transcript, (4800, 4800))
            self.assertEqual(self.watch.observe([entry], lambda _e: {'state': 'Working'}, {}, now=950.0, wall_now=4950.0), {})
            # Transcript unchanged for >= 900s -> triggers.
            os.utime(transcript, (4000, 4000))
            alerts = self.watch.observe([entry], lambda _e: {'state': 'Working'}, {}, now=950.0, wall_now=4950.0)
            self.assertEqual(alerts['%1']['kind'], 'silent_working')
            self.assertEqual(alerts['%1']['quiet_seconds'], 950)

    def test_wait_graph_exemptions_suppress_silent_working(self):
        cases = [
            ('background_work_hold', working_entry(), {'state': 'Working', 'closeHold': 'background'}, {}),
            ('backgroundWait', working_entry(), {'state': 'Working', 'backgroundWait': True}, {}),
            ('entry_tasks', working_entry(tasks=['job1']), {'state': 'Working'}, {}),
            ('info_tasks', working_entry(), {'state': 'Working', 'tasks': ['running']}, {}),
            ('running_watch', working_entry(watches=[{'state': 'running'}]), {'state': 'Working'}, {}),
            ('info_running_watch', working_entry(), {'state': 'Working', 'watches': [{'state': 'running'}]}, {}),
            ('crons', working_entry(crons=[{'id': 'c1'}]), {'state': 'Working'}, {}),
            ('info_crons', working_entry(), {'state': 'Working', 'crons': [{'id': 'c1'}]}, {}),
            ('wait_exempt_panes', working_entry(), {'state': 'Working'}, {'wait_exempt_panes': {'%1'}}),
        ]
        for label, entry, info, extra in cases:
            with self.subTest(case=label):
                watch = stall_watch.StallWatch(silent_seconds=60)
                watch.observe([entry], lambda _e, s=info: s, {}, now=0.0, wall_now=1000.0, **extra)
                alerts = watch.observe([entry], lambda _e, s=info: s, {}, now=120.0, wall_now=1120.0, **extra)
                self.assertEqual(alerts, {})

    def test_non_running_watch_does_not_exempt(self):
        entry = working_entry(watches=[{'state': 'done'}])
        self.watch.observe([entry], lambda _e: {'state': 'Working'}, {}, now=0.0, wall_now=1000.0)
        alerts = self.watch.observe([entry], lambda _e: {'state': 'Working'}, {}, now=900.0, wall_now=1900.0)
        self.assertEqual(alerts['%1']['kind'], 'silent_working')


class LifecycleAndSpendTests(unittest.TestCase):
    def setUp(self):
        self.tools_patch = mock.patch.object(factory, 'recent_tools', return_value=[])
        self.tools_patch.start()
        self.addCleanup(self.tools_patch.stop)

    def test_non_working_and_sleeping_states_reset_timer(self):
        watch = stall_watch.StallWatch(silent_seconds=60)
        entry = working_entry()
        watch.observe([entry], lambda _e: {'state': 'Working'}, {}, now=0.0, wall_now=1000.0)
        for state, sleeping in (('Idle', False), ('Approval', False), ('Working', True)):
            with self.subTest(state=state, sleeping=sleeping):
                e = working_entry(sleeping={'agent': 'claude', 'thread': 't1'}) if sleeping else entry
                self.assertEqual(watch.observe([e], lambda _e, s=state: {'state': s}, {}, now=50.0, wall_now=1050.0), {})
                # Must start a fresh 60s window after returning to Working.
                self.assertEqual(watch.observe([entry], lambda _e: {'state': 'Working'}, {}, now=80.0, wall_now=1080.0), {})
                self.assertEqual(watch.observe([entry], lambda _e: {'state': 'Working'}, {}, now=140.0, wall_now=1140.0)['%1']['kind'], 'silent_working')

    def test_spend_breach_routes_and_priority_below_tool_loop(self):
        watch = stall_watch.StallWatch(silent_seconds=900)
        cases = [
            (working_entry('%1', agent='antigravity', agy_credential='vertex'), 'antigravity:vertex'),
            (working_entry('%2', agent='antigravity', agy_credential='gemini-key'), 'antigravity:gemini-key'),
            (working_entry('%3', agent='codex', codex_profile='foundry'), 'codex:foundry'),
        ]
        for entry, route in cases:
            with self.subTest(route=route):
                alerts = watch.observe([entry], lambda _e: {'state': 'Working'}, {}, now=1.0, wall_now=100.0,
                                       spend_paused_routes={route})
                self.assertEqual(alerts[entry['id']]['kind'], 'spend_breach')
                self.assertIn(route, alerts[entry['id']]['detail'])

        # tool_loop wins over spend_breach.
        entry = working_entry('%1', agent='codex', codex_profile='foundry')
        failing = [tool('Bash', 'x', error=True) for _ in range(4)]
        with mock.patch.object(factory, 'recent_tools', return_value=failing):
            alerts = watch.observe([entry], lambda _e: {'state': 'Working'}, {}, now=2.0, wall_now=101.0,
                                   spend_paused_routes={'codex:foundry'})
        self.assertEqual(alerts['%1']['kind'], 'tool_loop')

    def test_prunes_closed_panes_and_resets_on_thread_change(self):
        watch = stall_watch.StallWatch(silent_seconds=60)
        e1 = working_entry('%1', thread='t1')
        e2 = working_entry('%2', thread='t2')
        watch.observe([e1, e2], lambda _e: {'state': 'Working'}, {}, now=0.0, wall_now=1000.0)
        alerts = watch.observe([e1, e2], lambda _e: {'state': 'Working'}, {}, now=60.0, wall_now=1060.0)
        self.assertEqual(set(alerts), {'%1', '%2'})
        self.assertEqual(set(watch.snapshot({'%1'})), {'%1'})
        self.assertEqual(watch.for_pane('%1')['kind'], 'silent_working')
        self.assertIsNone(watch.for_pane('%99'))

        # Close %2 and change thread on %1.
        e1_new = working_entry('%1', thread='t1-new')
        after = watch.observe([e1_new], lambda _e: {'state': 'Working'}, {}, now=100.0, wall_now=1100.0)
        self.assertEqual(after, {})
        self.assertIsNone(watch.for_pane('%2'))
        self.assertNotIn('%2', watch._working)
        # Fresh timer for %1 on new thread.
        self.assertEqual(watch.observe([e1_new], lambda _e: {'state': 'Working'}, {}, now=159.0, wall_now=1159.0), {})
        self.assertEqual(watch.observe([e1_new], lambda _e: {'state': 'Working'}, {}, now=160.0, wall_now=1160.0)['%1']['kind'], 'silent_working')


if __name__ == '__main__':
    unittest.main()

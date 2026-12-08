import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

import catalog
import claude_probe
import paths
import plan_usage
from own_time import own_time

INIT = {'commands': [{'name': 'compact', 'description': 'Free up context', 'argumentHint': '[focus]'},
                     {'name': 'simplify', 'description': 'Review the changed code (bundled)'}, {'name': ''}],
        'claude_code_version': '9.9.9', 'account': {'email': 'a@b.c', 'subscriptionType': 'Max', 'token': 'never'}}
USAGE_FIXTURE = Path(__file__).with_name('fixtures') / 'claude_2.1.339_usage' / 'usage_reply.json'


class ProbeTests(unittest.TestCase):
    def test_summarize_init_keeps_names_hints_and_account_only(self):
        found = claude_probe.summarize_init(INIT)
        self.assertEqual([item['name'] for item in found['commands']], ['compact', 'simplify'])
        self.assertEqual(found['commands'][0]['hint'], '[focus]')
        self.assertEqual(found['account'], {'email': 'a@b.c', 'plan': 'Max'})

    def test_ask_reads_matching_control_response(self):
        script = ('import json,sys\n'
                  'for line in sys.stdin:\n'
                  '    r=json.loads(line)\n'
                  '    print("noise"); print(json.dumps({"type":"system"}))\n'
                  '    print(json.dumps({"type":"control_response","response":{"subtype":"success","request_id":r["request_id"],"response":{"ok":r["request"]["subtype"]}}}), flush=True)\n')
        replies = claude_probe.ask(None, [{'subtype': 'initialize'}, {'subtype': 'other'}], 10, command=[sys.executable, '-c', script])
        self.assertEqual(replies, {'initialize': {'ok': 'initialize'}, 'other': {'ok': 'other'}})
        with self.assertRaises(RuntimeError):
            claude_probe.ask(None, [{'subtype': 'initialize'}], 10, command=[sys.executable, '-c', 'pass'])


class UsageTests(unittest.TestCase):
    def setUp(self):
        cache = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(paths, 'CACHE', cache))
        self.enterContext(mock.patch.object(claude_probe, '_usage', {'at': 0, 'report': None, 'error': None}))
        self.clock = mock.Mock(return_value=1796750000)
        self.enterContext(own_time(claude_probe, time=self.clock))
        self.messages = json.loads(USAGE_FIXTURE.read_text())['messages']
        self.messages.insert(0, {'type': 'system', 'subtype': 'init', 'claude_code_version': '2.1.339'})
        self.popen = self.enterContext(mock.patch.object(claude_probe.subprocess, 'Popen'))

    def reply(self):
        process = mock.Mock(stdin=mock.Mock(wraps=io.StringIO()),
                            stdout=io.StringIO('noise\n' + ''.join(json.dumps(row) + '\n' for row in self.messages)))
        self.popen.return_value = process
        result = claude_probe.check_usage(60)
        process.kill.assert_called_once()
        process.wait.assert_called_once()
        return result, process

    def test_usage_reads_fixture_and_sends_only_initialize_and_usage(self):
        entry, process = self.reply()
        self.popen.assert_called_once()
        self.assertEqual(self.popen.call_args.args, (claude_probe.COMMAND,))
        self.assertEqual([json.loads(call.args[0]) for call in process.stdin.write.call_args_list], [
            {'type': 'control_request', 'request_id': 'initialize', 'request': {'subtype': 'initialize'}},
            {'type': 'user', 'message': {'role': 'user', 'content': '/usage'}, 'parent_tool_use_id': None, 'session_id': ''},
        ])
        report = entry['report']
        self.assertEqual(report, plan_usage.latest('claude'))
        self.assertEqual((report['reported_at'], report['source'], report['plan'], report['session_limit']),
                         (self.clock.return_value, 'live', None, False))
        self.assertEqual(report['windows'], [
            {'label': '7d', 'name': 'Current week (all models)', 'percent': 25, 'resets_at': 1797253200.499074,
             'period': 'weekly', 'headline': True, 'severity': 'normal', 'scope': None},
            {'label': '7d Fable', 'name': 'Current week (Fable)', 'percent': 2, 'resets_at': 1797253200.499361,
             'period': 'weekly_scoped', 'headline': False, 'severity': 'normal', 'scope': 'model'},
        ])
        self.assertEqual(claude_probe.check_usage(60), entry)
        self.popen.assert_called_once()

    def test_zero_percent_session_and_highest_percent_fallback(self):
        limits = self.messages[1]['usage_report']['rate_limits']['limits']
        limits[0]['is_active'] = False
        limits.append({'kind': 'session', 'group': 'session', 'percent': 0,
                       'resets_at': '2026-12-08T14:00:00Z', 'severity': 'normal', 'is_active': False})
        limits.append({'kind': 'future', 'group': 'weekly', 'percent': 55,
                       'scope': {'surface': {'display_name': 'Web'}}, 'resets_at': None})
        report = self.reply()[0]['report']
        self.assertTrue(report['session_limit'])
        self.assertEqual(report['windows'][2], {
            'label': '5h', 'name': 'Current session', 'period': 'session', 'percent': 0,
            'resets_at': 1796738400, 'severity': 'normal', 'headline': False, 'scope': None})
        self.assertEqual(report['windows'][3], {
            'label': 'Weekly limit (Web)', 'name': 'Weekly limit (Web)', 'period': 'future', 'percent': 55,
            'resets_at': None, 'severity': None, 'headline': True, 'scope': 'surface'})
        self.assertEqual(sum(window['headline'] for window in report['windows']), 1)

    def test_first_report_and_active_row_win(self):
        limits = self.messages[1]['usage_report']['rate_limits']['limits']
        limits[1]['percent'] = 90
        self.messages.insert(2, {'type': 'assistant', 'usage_report': {'rate_limits': {'limits': []}}})
        report = self.reply()[0]['report']
        self.assertEqual([window['headline'] for window in report['windows']], [True, False])

    def test_empty_list_is_a_new_reply_without_a_session_limit(self):
        self.messages[1]['usage_report']['rate_limits']['limits'] = []
        report = self.reply()[0]['report']
        self.assertEqual(report['windows'], [])
        self.assertIs(report['session_limit'], False)
        self.assertEqual(report, plan_usage.latest('claude'))

    def test_null_limits_keep_the_last_reply(self):
        first, _ = self.reply()
        self.messages[1]['usage_report']['rate_limits']['limits'] = None
        self.clock.return_value += 60
        entry, _ = self.reply()
        self.assertEqual(entry['error'], 'Claude Code could not read plan usage just now. Showing the last reply.')
        self.assertEqual(entry['report'], first['report'])
        self.assertEqual(plan_usage.latest('claude'), first['report'])

    def test_null_rate_limits_without_a_saved_reply(self):
        self.messages[1]['usage_report']['rate_limits'] = None
        entry, _ = self.reply()
        self.assertEqual(entry['error'], 'Claude Code could not read plan usage just now. No reply yet.')
        self.assertIsNone(plan_usage.latest('claude'))

    def test_missing_report_names_the_cli_version(self):
        self.messages[1].pop('usage_report')
        entry, _ = self.reply()
        self.assertEqual(entry['error'],
                         'Claude Code 2.1.339 sent no plan usage. Plan limits apply to claude.ai subscriptions only.')
        self.assertIsNone(entry['report'])

    def test_model_reply_stops_the_check_at_its_first_message(self):
        # A future version that sends /usage to the model: the first assistant message has no usage_report.
        self.messages[1:] = [
            {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'tool_use', 'name': 'Bash'}]}},
            {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'tool_result'}]}},
            {'type': 'assistant', 'usage_report': {'rate_limits': {'limits': []}}},
            {'type': 'result', 'subtype': 'success', 'num_turns': 2},
        ]
        lines = []
        stdout = io.StringIO('noise\n' + ''.join(json.dumps(row) + '\n' for row in self.messages))
        self.popen.return_value = mock.Mock(stdin=io.StringIO(), stdout=mock.Mock(
            readline=lambda: lines.append(stdout.readline()) or lines[-1], close=stdout.close))
        entry = claude_probe.check_usage(60)
        self.assertEqual(entry['error'],
                         'Claude Code 2.1.339 sent no plan usage. Plan limits apply to claude.ai subscriptions only.')
        self.assertIsNone(plan_usage.latest('claude'))
        self.assertEqual(len(lines), 3)  # noise, init, the model's first message; then the process is killed
        self.popen.return_value.kill.assert_called_once()

    def test_eof_before_result_is_an_error(self):
        del self.messages[1:]
        entry, _ = self.reply()
        self.assertEqual(entry['error'], 'Claude stopped before it answered /usage.')
        self.assertIsNone(plan_usage.latest('claude'))


class CommandCacheTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.claude = root / 'config'
        self.project = root / 'project'
        self.cwd = self.project / 'nested'
        self.cwd.mkdir(parents=True)
        (self.project / '.git').mkdir()
        self.enterContext(mock.patch.object(claude_probe.paths, 'CLAUDE', self.claude))
        self.enterContext(mock.patch.object(claude_probe, '_init', {}))
        self.ask = self.enterContext(mock.patch.object(claude_probe, 'ask', return_value={'initialize': INIT}))

    def test_new_skill_refreshes_and_waits_for_an_in_flight_probe(self):
        skills = self.claude / 'skills'
        skills.mkdir(parents=True)
        first = claude_probe.commands(self.cwd)
        (skills / 'new-skill').mkdir()
        release = threading.Event()

        def refresh(*_args):
            if not release.wait(5):
                raise RuntimeError('test did not release the probe')
            return {'initialize': {'commands': [{'name': 'new-skill'}]}}

        self.ask.side_effect = refresh
        try:
            self.assertIsNone(claude_probe.commands(self.cwd, wait=0))
            thread = claude_probe._init[self.cwd]['thread']
            join = thread.join

            def release_and_join(timeout):
                release.set()
                join(timeout)

            with mock.patch.object(thread, 'join', side_effect=release_and_join) as wait:
                fresh = claude_probe.commands(self.cwd)
                wait.assert_called_once()
        finally:
            release.set()
        self.assertNotEqual(fresh, first)
        self.assertEqual([item['name'] for item in fresh['commands']], ['new-skill'])
        self.assertEqual(self.ask.call_count, 2)

    def test_unchanged_skill_reuses_the_probe_within_ttl(self):
        (self.claude / 'skills' / 'existing').mkdir(parents=True)
        first = claude_probe.commands(self.cwd)
        self.assertIsNotNone(first)
        self.assertIs(claude_probe.commands(self.cwd), first)
        self.ask.assert_called_once()

    def test_edit_in_project_ancestor_refreshes_without_a_directory_change(self):
        skill = self.project / '.claude' / 'skills' / 'example' / 'SKILL.md'
        skill.parent.mkdir(parents=True)
        skill.write_text('Before')
        stamp = skill.stat().st_mtime_ns
        claude_probe.commands(self.cwd)
        skill.write_text('After')
        os.utime(skill, ns=(stamp, stamp + 1_000_000_000))
        self.ask.return_value = {'initialize': {'commands': [{'name': 'example', 'description': 'After'}]}}
        fresh = claude_probe.commands(self.cwd)
        self.assertEqual(fresh['commands'][0]['description'], 'After')
        self.assertEqual(self.ask.call_count, 2)

    def test_enabled_plugin_command_edit_refreshes(self):
        command = self.claude / 'plugins' / 'cache' / 'market' / 'example' / '1' / 'commands' / 'review.md'
        command.parent.mkdir(parents=True)
        (self.claude / 'settings.json').write_text('{"enabledPlugins": {"example@market": true}}')
        command.write_text('Before')
        stamp = command.stat().st_mtime_ns
        claude_probe.commands(self.cwd)
        command.write_text('After')
        os.utime(command, ns=(stamp, stamp + 1_000_000_000))
        self.ask.return_value = {'initialize': {'commands': [{'name': 'example:review', 'description': 'After'}]}}
        fresh = claude_probe.commands(self.cwd)
        self.assertEqual(fresh['commands'][0]['description'], 'After')
        self.assertEqual(self.ask.call_count, 2)


class MergeTests(unittest.TestCase):
    def test_probe_list_first_then_terminal_only_builtins(self):
        docs = [{'name': 'compact', 'description': 'Doc text', 'aliases': [], 'kind': 'builtin'},
                {'name': 'status', 'description': 'Show account', 'aliases': [], 'kind': 'builtin'},
                {'name': 'usage', 'description': 'Show usage', 'aliases': ['cost', 'stats'], 'kind': 'builtin'}]
        with mock.patch.object(catalog, 'claude_builtins', return_value=docs):
            items = catalog.merged_commands(claude_probe.summarize_init(INIT))
        by = {item['name']: item for item in items}
        self.assertEqual([item['name'] for item in items], ['compact', 'simplify', 'status', 'usage'])
        self.assertEqual(by['simplify']['description'], 'Review the changed code')
        self.assertEqual(by['simplify']['kind'], 'skill')
        self.assertEqual(by['compact']['hint'], '[focus]')
        self.assertTrue(by['status']['description'].startswith(catalog.TERMINAL))
        self.assertEqual(by['usage']['aliases'], ['cost', 'stats'])


if __name__ == '__main__':
    unittest.main()

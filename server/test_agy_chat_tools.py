"""Antigravity chat tool summaries, folder-relative paths, tool details, and update_steps parsing (B1509)."""
import unittest_isolated  # noqa: F401
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agents
import antigravity
import paths
import server
import tool_details


FIXTURE_1531 = Path(__file__).parent / 'fixtures/antigravity_1.5.31_tools/transcript.jsonl'
FIXTURE_1519 = Path(__file__).parent / 'fixtures/antigravity_1.5.19/transcript.jsonl'


class AgyToolFormattingTests(unittest.TestCase):
    def test_tool_lines_cover_every_agy_tool_and_strip_cwd_and_home(self):
        fake_home = Path('/users/alice')
        cwd = '/users/alice/work/repo'
        with patch.object(paths, 'HOME', fake_home):
            cases = [
                ({'name': 'read_file', 'args': {'Path': '"/users/alice/work/repo/server/antigravity.py"'}},
                 'Read server/antigravity.py'),
                ({'name': 'read_file', 'args': {'Path': '"/users/alice/notes/plan.md"'}},
                 'Read ~/notes/plan.md'),
                ({'name': 'edit_file', 'args': {'Path': '"/users/alice/work/repo/ui/src/Chat.tsx"'}},
                 'Edited ui/src/Chat.tsx'),
                ({'name': 'write_file', 'args': {'Path': '"/users/alice/work/repo/ui/src/Steps.tsx"'}},
                 'Wrote ui/src/Steps.tsx'),
                ({'name': 'view_file', 'args': {'AbsolutePath': '/users/alice/work/repo/README.md'}},
                 'Read README.md'),
                ({'name': 'run_command', 'args': {
                    'CommandLine': '"git -C /users/alice/work/repo status && ls /users/alice/work/repo/server/"',
                    'toolSummary': '"Check repo status"',
                }}, 'Ran git -C . status && ls server/'),
                ({'name': 'run_command', 'args': {
                    'CommandLine': '"python3 /users/alice/scripts/check.py --flag"',
                }}, 'Ran python3 ~/scripts/check.py --flag'),
                ({'name': 'search_web', 'args': {'query': '"wcag focus ring"', 'domain': '"w3.org"'}},
                 'Searched web: wcag focus ring (w3.org)'),
                ({'name': 'manage_task', 'args': {'Action': '"status"', 'TaskId': '"task-7"'}},
                 'Check task task-7'),
                ({'name': 'manage_task', 'args': {'Action': '"list"'}},
                 'List tasks'),
                ({'name': 'update_steps', 'args': {'steps': json.dumps([
                    {'status': 'done', 'title': 'One'},
                    {'status': 'in_progress', 'title': 'Two'},
                ])}}, 'Updated steps (1/2)'),
                ({'name': 'call_mcp_tool', 'args': {
                    'ServerName': '"tether_browser"',
                    'ToolName': '"browser_navigate"',
                    'Arguments': '{"url":"http://127.0.0.1:8080/chat/"}',
                }}, 'MCP tether_browser/browser_navigate http://127.0.0.1:8080/chat/'),
                ({'name': 'list_resources', 'args': {'ServerName': '"tether_browser"'}},
                 'Listed resources tether_browser'),
                ({'name': 'read_resource', 'args': {'ServerName': '"tether_browser"', 'Uri': '"browser://tabs"'}},
                 'Read resource browser://tabs'),
                ({'name': 'invoke_subagent', 'args': {'TypeName': '"research"', 'Role': '"Codebase Researcher"'}},
                 'Agent: Codebase Researcher'),
            ]
            for call, expected in cases:
                with self.subTest(call=call['name'], expected=expected):
                    self.assertEqual(antigravity.agy_tool_line(call, cwd=cwd), expected)

    def test_cwd_prefix_does_not_match_sibling_directory_name(self):
        fake_home = Path('/users/alice')
        cwd = '/users/alice/work/repo'
        with patch.object(paths, 'HOME', fake_home):
            call = {'name': 'read_file', 'args': {'Path': '"/users/alice/work/repo-extra/file.py"'}}
            self.assertEqual(antigravity.agy_tool_line(call, cwd=cwd), 'Read ~/work/repo-extra/file.py')

    def test_home_paths_shortened_across_delimiters_prompts_and_summaries(self):
        fake_home = Path('/users/alice')
        cwd = '/users/alice/work/repo'
        with patch.object(paths, 'HOME', fake_home):
            cases = [
                # _short_command after backtick, (, |, \| and before =, \|, $
                ({'name': 'run_command', 'args': {
                    'CommandLine': '"grep -E \\"a|/users/alice/apps/tether$\\" && echo `/users/alice/bin/run` (/users/alice/notes/a.md)"',
                    'toolSummary': '"Find tabs working in /users/alice/apps/tether"',
                }}, 'Ran grep -E "a|~/apps/tether$" && echo `~/bin/run` (~/notes/a.md)',
                    'Find tabs working in ~/apps/tether',
                    'grep -E "a|~/apps/tether$" && echo `~/bin/run` (~/notes/a.md)'),
                ({'name': 'run_command', 'args': {
                    'CommandLine': '"grep -n \\"foo\\\\|/users/alice\\\\|bar\\" && python3 -c \'print(\\"/users/alice=\\")\'"',
                }}, 'Ran grep -n "foo\\|~\\|bar" && python3 -c \'print("~=")\'',
                    None,
                    'grep -n "foo\\|~\\|bar" && python3 -c \'print("~=")\''),
                # invoke_subagent prompt with backticks
                ({'name': 'invoke_subagent', 'args': {
                    'Role': '"Auditor"',
                    'Prompt': '"Audit failures in `/users/alice/apps/tether` (read-only)."',
                }}, 'Agent: Auditor', 'Auditor', 'Audit failures in `~/apps/tether` (read-only).'),
                # schedule prompt
                ({'name': 'schedule', 'args': {
                    'DurationSeconds': '30',
                    'Prompt': '"Check sibling in /users/alice/apps/tether-wt/demo."',
                }}, 'Scheduled 30s', None, '30s · Check sibling in ~/apps/tether-wt/demo.'),
                # send_message title
                ({'name': 'send_message', 'args': {
                    'Recipient': '"conv-1"',
                    'Message': '"# Audit in `/users/alice/apps/tether`\\nDetails"',
                }}, 'Messaged conv-1', None, '# Audit in `~/apps/tether`'),
                # update_steps with skipped steps
                ({'name': 'update_steps', 'args': {'steps': json.dumps([
                    {'status': 'done', 'title': 'One'},
                    {'status': 'done', 'title': 'Two'},
                    {'status': 'done', 'title': 'Three'},
                    {'status': 'skipped', 'title': 'Four'},
                ])}}, 'Updated steps (3/4, 1 skipped)', None, '3/4 · 1 skipped'),
                ({'name': 'update_steps', 'args': {'steps': json.dumps([
                    {'status': 'done', 'title': 'One'},
                    {'status': 'skipped', 'title': 'Two'},
                    {'status': 'in_progress', 'title': 'Check /users/alice/notes'},
                    {'status': 'pending', 'title': 'Four'},
                ])}}, 'Updated steps (1/4, 1 skipped)', None, '1/4 · 1 skipped · Check ~/notes'),
            ]
            for call, exp_line, exp_desc, exp_title in cases:
                with self.subTest(call=call['name'], exp_title=exp_title):
                    summary = antigravity._agy_tool_summary(call, '1.t0', cwd=cwd)
                    self.assertEqual(antigravity.agy_tool_line(call, cwd=cwd), exp_line)
                    self.assertEqual(summary.get('description'), exp_desc)
                    self.assertEqual(summary['title'], exp_title)
                    for field in (exp_line, summary.get('description') or '', summary['title']):
                        self.assertNotIn('/users/alice', field)


class AgySnapshotToolsAndStepsTests(unittest.TestCase):
    def test_1531_fixture_builds_structured_tool_group_and_latest_steps(self):
        entry = {
            'id': '%1',
            'agent': 'antigravity',
            'thread': 'fixture-1531',
            'transcript': str(FIXTURE_1531),
            'cwd': '/workspace/project',
            'writable': True,
        }
        snap = antigravity.snapshot(entry, server.display_text, agents.records, agents.usage)
        actions = [m for m in snap['messages'] if m.get('kind') == 'actions']
        self.assertEqual(len(actions), 3)

        first_group = actions[0]['tools']
        self.assertEqual([t['id'] for t in first_group], [
            '1.t0', '1.t1', '1.t2', '1.t3',
            '6.t0', '6.t1', '6.t2',
            '10.t0', '10.t1', '10.t2', '10.t3', '10.t4',
            '16.t0', '16.t1',
        ])
        by_id = {t['id']: t for t in first_group}
        self.assertEqual(by_id['1.t1']['name'], 'read_file')
        self.assertEqual(by_id['1.t1']['title'], 'src/greet.py')
        self.assertEqual(by_id['1.t1']['status'], 'complete')
        self.assertFalse(by_id['1.t1']['is_error'])
        self.assertEqual(by_id['1.t1']['started'], '2026-12-15T12:00:02Z')
        self.assertEqual(by_id['1.t1']['ended'], '2026-12-15T12:00:04Z')

        self.assertEqual(by_id['1.t3']['description'], 'List tasks')
        self.assertEqual(by_id['1.t3']['title'], '')
        self.assertEqual(by_id['6.t1']['title'], 'src/greet.py')
        self.assertEqual(by_id['6.t2']['title'], 'tests/test_greet.py')

        # Non-zero exit_code marks the command tool as an error, and strips cwd.
        self.assertEqual(by_id['10.t0']['description'], 'Run greeting test')
        self.assertEqual(by_id['10.t0']['title'], 'python3 tests/test_greet.py')
        self.assertTrue(by_id['10.t0']['is_error'])
        self.assertEqual(by_id['10.t0']['status'], 'complete')

        # MCP tool shows server/tool + url hint.
        self.assertEqual(by_id['10.t1']['description'], 'tether_browser · browser_navigate')
        self.assertEqual(by_id['10.t1']['title'], 'http://127.0.0.1:8080/preview')

        # status: ERROR on GENERIC marks read_resource as failed.
        self.assertTrue(by_id['10.t3']['is_error'])
        self.assertEqual(by_id['10.t3']['status'], 'complete')

        # Successful retry has is_error=False.
        self.assertFalse(by_id['16.t1']['is_error'])
        self.assertEqual(by_id['16.t1']['title'], 'PYTHONPATH=. python3 tests/test_greet.py')

        # Latest steps come from step 19 (final update_steps), marked stale by later USER_INPUT at step 21.
        self.assertEqual(snap['steps'], [
            {'status': 'done', 'title': 'Read greeting helper'},
            {'status': 'done', 'title': 'Edit greeting helper'},
            {'status': 'done', 'title': 'Run unit tests'},
            {'status': 'skipped', 'title': 'Check preview in browser'},
        ])
        self.assertTrue(snap.get('steps_stale'))

        # Cut run_command in step 22 decodes its first line cleanly (no leading quote or literal \n).
        cut_group = {t['id']: t for t in actions[2]['tools']}
        self.assertEqual(cut_group['22.t3']['title'], 'python3 tests/run_all.py --verbose')
        self.assertEqual(cut_group['22.t3']['description'], 'Run full script')

    def test_1519_fixture_marks_errors_and_extracts_steps(self):
        entry = {
            'id': '%2',
            'agent': 'antigravity',
            'thread': 'fixture-1519',
            'transcript': str(FIXTURE_1519),
            'cwd': '/workspace/agyrun',
            'writable': True,
        }
        snap = antigravity.snapshot(entry, server.display_text, agents.records, agents.usage)
        actions = [m for m in snap['messages'] if m.get('kind') == 'actions']
        self.assertTrue(actions)
        first_tools = actions[0]['tools']
        self.assertEqual([t['is_error'] for t in first_tools], [True, True])
        self.assertEqual(len(snap['steps']), 6)
        self.assertTrue(all(step['status'] == 'done' for step in snap['steps']))

    def test_steps_update_on_rewrites_clear_on_empty_and_ignore_malformed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'transcript.jsonl'
            rows = [
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'tool_calls': [
                    {'name': 'update_steps', 'args': {'steps': json.dumps([{'status': 'in_progress', 'title': 'Old'}])}}
                ]},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'tool_calls': [
                    {'name': 'update_steps', 'args': {'steps': json.dumps([
                        {'status': 'done', 'title': 'Step one'},
                        {'status': 'in_progress', 'title': 'Step two'},
                    ])}}
                ]},
                {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'tool_calls': [
                    {'name': 'update_steps', 'args': {'steps': '{not json'}}
                ]},
            ]
            path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
            entry = {'id': '%3', 'agent': 'antigravity', 'thread': 't3', 'transcript': str(path), 'writable': True}
            snap = antigravity.snapshot(entry, server.display_text, agents.records, agents.usage)
            self.assertEqual(snap['steps'], [
                {'status': 'done', 'title': 'Step one'},
                {'status': 'in_progress', 'title': 'Step two'},
            ])

            # Pending tool call with no GENERIC result yet stays status='pending'.
            actions = [m for m in snap['messages'] if m.get('kind') == 'actions']
            self.assertEqual(actions[0]['tools'][0]['status'], 'pending')

            # Clearing steps with an empty list removes steps from the snapshot.
            rows.append({'step_index': 5, 'type': 'PLANNER_RESPONSE', 'tool_calls': [
                {'name': 'update_steps', 'args': {'steps': '[]'}}
            ]})
            path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
            snap = antigravity.snapshot(entry, server.display_text, agents.records, agents.usage)
            self.assertNotIn('steps', snap)
            self.assertNotIn('steps_stale', snap)

    def test_steps_marked_stale_on_later_user_input_and_cleared_by_new_update_steps(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'transcript.jsonl'
            rows = [
                {'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>Turn 1</USER_REQUEST>'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'tool_calls': [
                    {'name': 'update_steps', 'args': {'steps': json.dumps([
                        {'status': 'in_progress', 'title': 'Old step'},
                    ])}}
                ]},
            ]
            path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
            entry = {'id': '%4', 'agent': 'antigravity', 'thread': 't4', 'transcript': str(path), 'writable': True}
            snap = antigravity.snapshot(entry, server.display_text, agents.records, agents.usage)
            self.assertEqual(snap['steps'], [{'status': 'in_progress', 'title': 'Old step'}])
            self.assertNotIn('steps_stale', snap)

            # A new user turn marks the old step list stale without hiding it.
            rows.append({'step_index': 2, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>Turn 2</USER_REQUEST>'})
            path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
            snap = antigravity.snapshot(entry, server.display_text, agents.records, agents.usage)
            self.assertEqual(snap['steps'], [{'status': 'in_progress', 'title': 'Old step'}])
            self.assertTrue(snap.get('steps_stale'))

            # A fresh update_steps clears the stale mark.
            rows.append({'step_index': 3, 'type': 'PLANNER_RESPONSE', 'tool_calls': [
                {'name': 'update_steps', 'args': {'steps': json.dumps([
                    {'status': 'in_progress', 'title': 'New step'},
                ])}}
            ]})
            path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
            snap = antigravity.snapshot(entry, server.display_text, agents.records, agents.usage)
            self.assertEqual(snap['steps'], [{'status': 'in_progress', 'title': 'New step'}])
            self.assertNotIn('steps_stale', snap)

    def test_running_and_canceled_generic_results_complete_without_spinning(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'transcript.jsonl'
            rows = [
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'created_at': '2026-12-16T04:00:00Z', 'tool_calls': [
                    {'name': 'run_command', 'args': {
                        'CommandLine': '"python3 scripts/watch.py"',
                        'toolSummary': '"Start background watcher"',
                    }},
                    {'name': 'run_command', 'args': {
                        'CommandLine': '"python3 scripts/slow.py"',
                        'toolSummary': '"Run slow check"',
                    }},
                    {'name': 'call_mcp_tool', 'args': {
                        'ServerName': '"tether_browser"',
                        'ToolName': '"browser_click"',
                    }},
                ]},
                {'step_index': 2, 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': '2026-12-16T04:00:01Z',
                 'content': 'Created At: 2026-12-16T04:00:01Z\nTool is running as a background task with task id: conv/task-7\nTask Description: python3 scripts/watch.py'},
                {'step_index': 3, 'type': 'GENERIC', 'status': 'CANCELED', 'created_at': '2026-12-16T04:00:02Z',
                 'content': 'Created At: 2026-12-16T04:00:02Z\nCompleted At: 2026-12-16T04:00:05Z\nStep was canceled'},
                {'step_index': 4, 'type': 'GENERIC', 'status': 'CANCELED', 'created_at': '2026-12-16T04:00:06Z',
                 'content': 'Created At: 2026-12-16T04:00:06Z'},
            ]
            path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
            entry = {'id': '%5', 'agent': 'antigravity', 'thread': 't5', 'transcript': str(path), 'writable': True}
            snap = antigravity.snapshot(entry, server.display_text, agents.records, agents.usage)
            actions = [m for m in snap['messages'] if m.get('kind') == 'actions']
            tools = {t['id']: t for t in actions[0]['tools']}

            # RUNNING = complete, not error, Background note, ended == started (no fake timer).
            self.assertEqual(tools['1.t0']['status'], 'complete')
            self.assertFalse(tools['1.t0']['is_error'])
            self.assertEqual(tools['1.t0']['note'], 'Background')
            self.assertEqual(tools['1.t0']['started'], '2026-12-16T04:00:01Z')
            self.assertEqual(tools['1.t0']['ended'], '2026-12-16T04:00:01Z')

            # CANCELED = complete and failed.
            self.assertEqual(tools['1.t1']['status'], 'complete')
            self.assertTrue(tools['1.t1']['is_error'])
            self.assertEqual(tools['1.t1']['note'], 'Stopped')
            self.assertEqual(tools['1.t1']['ended'], '2026-12-16T04:00:05Z')

            self.assertEqual(tools['1.t2']['status'], 'complete')
            self.assertTrue(tools['1.t2']['is_error'])

            # tool_detail explains both clearly and never reports pending.
            config = {'agent': 'antigravity', 'transcript': path}
            bg_detail = tool_details.lookup(config, '1.t0')
            self.assertEqual(bg_detail['status'], 'complete')
            self.assertFalse(bg_detail['is_error'])
            self.assertEqual(bg_detail['note'], 'Background')
            self.assertIn('Continued in the background.', bg_detail['detail'])
            self.assertNotIn('Result pending or unavailable.', bg_detail['detail'])

            canceled_detail = tool_details.lookup(config, '1.t1')
            self.assertEqual(canceled_detail['status'], 'complete')
            self.assertTrue(canceled_detail['is_error'])
            self.assertIn('Step was canceled', canceled_detail['detail'])

            empty_canceled = tool_details.lookup(config, '1.t2')
            self.assertEqual(empty_canceled['status'], 'complete')
            self.assertTrue(empty_canceled['is_error'])
            self.assertIn('Step was canceled.', empty_canceled['detail'])


class AgyToolDetailLookupTests(unittest.TestCase):
    def test_lookup_returns_diff_command_steps_mcp_and_error_details(self):
        config = {'agent': 'antigravity', 'transcript': FIXTURE_1531, 'cwd': '/workspace/project'}

        edit = tool_details.lookup(config, '6.t1')
        self.assertEqual(edit['format'], 'diff')
        self.assertEqual(edit['status'], 'complete')
        self.assertFalse(edit['is_error'])
        self.assertIn('--- a/src/greet.py\n+++ b/src/greet.py', edit['detail'])
        self.assertIn('-    return f"Bye, {name}"', edit['detail'])
        self.assertIn('+    return f"Hello, {name}"', edit['detail'])

        cmd = tool_details.lookup(config, '10.t0')
        self.assertEqual(cmd['format'], 'text')
        self.assertTrue(cmd['is_error'])
        self.assertIn('python3 /workspace/project/tests/test_greet.py', cmd['detail'])
        self.assertIn("ModuleNotFoundError: No module named 'src'", cmd['detail'])
        self.assertNotIn('Created At:', cmd['detail'])

        steps_detail = tool_details.lookup(config, '19.t0')
        self.assertEqual(steps_detail['status'], 'complete')
        self.assertIn('✓ Read greeting helper', steps_detail['detail'])
        self.assertIn('– Check preview in browser', steps_detail['detail'])

        mcp = tool_details.lookup(config, '10.t1')
        self.assertIn('tether_browser / browser_navigate', mcp['detail'])
        self.assertIn('http://127.0.0.1:8080/preview', mcp['detail'])
        self.assertIn('Navigated to http://127.0.0.1:8080/preview', mcp['detail'])

        err = tool_details.lookup(config, '10.t3')
        self.assertTrue(err['is_error'])
        self.assertIn('resource not found', err['detail'])

        with self.assertRaises(ValueError):
            tool_details.lookup(config, '99.t0')

    def test_lookup_handles_multi_edit_and_pending_call(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'transcript.jsonl'
            rows = [
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'created_at': '2026-12-15T12:00:00Z', 'tool_calls': [
                    {'name': 'edit_file', 'args': {
                        'Path': '"/workspace/project/a.py"',
                        'Edits': json.dumps([
                            {'Target': 'alpha = 1', 'Replacement': 'alpha = 2'},
                            {'Target': 'beta = 3', 'Replacement': 'beta = 4'},
                        ]),
                    }},
                ]},
            ]
            path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
            detail = tool_details.lookup({'agent': 'antigravity', 'transcript': path, 'cwd': '/workspace/project'}, '1.t0')
            self.assertEqual(detail['format'], 'diff')
            self.assertEqual(detail['status'], 'pending')
            self.assertIn('-alpha = 1\n+alpha = 2', detail['detail'])
            self.assertIn('-beta = 3\n+beta = 4', detail['detail'])

    def test_lookup_decodes_truncated_write_edit_and_command_arguments(self):
        config = {'agent': 'antigravity', 'transcript': FIXTURE_1531, 'cwd': '/workspace/project'}
        note = 'Antigravity kept only the start of this in its transcript.'

        # write_file with cut Content (ends with 3 backslashes -> drops last 1, keeps 1 literal backslash).
        written = tool_details.lookup(config, '22.t0')
        self.assertEqual(written['format'], 'text')
        self.assertTrue(written['truncated'])
        self.assertTrue(written['detail'].startswith('line one\nline two\n"quoted"\\'))
        self.assertNotIn('\\n', written['detail'])
        self.assertIn(note, written['detail'])

        # edit_file with cut Edits -> format='text' with note + result, never 'diff'.
        cut_edits = tool_details.lookup(config, '22.t1')
        self.assertEqual(cut_edits['format'], 'text')
        self.assertTrue(cut_edits['truncated'])
        self.assertIn(note, cut_edits['detail'])
        self.assertIn('Applied 2 edits', cut_edits['detail'])

        # edit_file with cut Target/Replacement (Target ends inside \u12 escape -> decoded cleanly).
        cut_diff = tool_details.lookup(config, '22.t2')
        self.assertEqual(cut_diff['format'], 'diff')
        self.assertTrue(cut_diff['truncated'])
        self.assertIn('-def old():\n-    return 1', cut_diff['detail'])
        self.assertIn('+def new():\n+    return 2', cut_diff['detail'])
        self.assertNotIn('\\n', cut_diff['detail'])
        self.assertIn(note, cut_diff['detail'])

        # run_command with cut CommandLine (ends with lone backslash -> decoded cleanly).
        cut_cmd = tool_details.lookup(config, '22.t3')
        self.assertEqual(cut_cmd['format'], 'text')
        self.assertTrue(cut_cmd['truncated'])
        self.assertTrue(cut_cmd['detail'].startswith('python3 /workspace/project/tests/run_all.py --verbose\necho done'))
        self.assertNotIn('\\n', cut_cmd['detail'])
        self.assertIn(note, cut_cmd['detail'])
        self.assertIn('all ok', cut_cmd['detail'])

    def test_decode_cut_string_edge_cases(self):
        cases = [
            ('"abc\\\\\n<truncated 10 bytes>', 'abc\\'),        # even 2 backslashes -> preserved literal \
            ('"abc\\\\\\\n<truncated 10 bytes>', 'abc\\'),     # odd 3 backslashes -> drops 1, keeps 1 literal \
            ('"abc\\\n<truncated 10 bytes>', 'abc'),           # odd 1 backslash -> drops it
            ('"abc\\u00\n<truncated 10 bytes>', 'abc'),        # incomplete \uXXXX -> dropped
            ('"abc\\\\u00\n<truncated 10 bytes>', 'abc\\u00'),  # escaped \\ followed by u00 -> preserved
            ('"ok\\ud83d\n<truncated 10 bytes>', 'ok'),        # dangling high surrogate -> stripped for UTF-8 safety
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                value, cut = antigravity._decode_agy_arg(raw)
                self.assertTrue(cut)
                self.assertEqual(value, expected)
                value.encode('utf-8')


if __name__ == '__main__':
    unittest.main()

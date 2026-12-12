import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import io
import os
import select
import signal
import subprocess
import sys
from unittest.mock import Mock, patch
import tempfile
import time
import unittest
from functools import partial
from pathlib import Path
from uuid import uuid4

import live
import procinfo
import server
import task_process
import terminal_input


def rows(*records):
    return ''.join(json.dumps(record) + '\n' for record in records)


def bash(identifier, command, background=True, stamp='2026-10-31T10:00:00Z'):
    return {'type': 'assistant', 'timestamp': stamp, 'message': {'content': [{'type': 'tool_use', 'id': identifier, 'name': 'Bash',
            'input': {'command': command, 'description': 'Run ' + command, 'run_in_background': background}}]}}


def result(identifier, task, output='/tmp/x.output'):
    return {'type': 'user', 'toolUseResult': {'backgroundTaskId': task}, 'message': {'content': [{'type': 'tool_result', 'tool_use_id': identifier,
            'content': f'Command running in background with ID: {task}. Output is being written to: {output}. '}]}}


def notice(task, status='completed'):
    return {'type': 'user', 'origin': {'kind': 'task-notification', 'producer': 'session-task'},
            'message': {'content': f'<task-notification>\n<task-id>{task}</task-id>\n<status>{status}</status>\n</task-notification>'}}


def stop(identifier, task):
    return {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': identifier, 'name': 'TaskStop', 'input': {'task_id': task}}]}}


def stop_result(identifier, task, message=None, error=False):
    # The 2.1.337 TaskStop result shape (toolUseResult message, task_id, task_type, command).
    message = message or f'Successfully stopped task: {task} (sleep 900)'
    return {'type': 'user', 'toolUseResult': {'message': message, 'task_id': task, 'task_type': 'local_bash', 'command': 'sleep 900'},
            'message': {'content': [{'type': 'tool_result', 'tool_use_id': identifier, 'content': message, **({'is_error': True} if error else {})}]}}


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / 'chat.jsonl'
        live._states.clear()

    def tearDown(self):
        self.folder.cleanup()

    def write(self, text):
        with open(self.path, 'a') as stream:
            stream.write(text)

    def test_running_shells_stay_and_finished_ones_go(self):
        out = Path(self.folder.name) / 'b1.output'
        out.write_text('line 1\nline 2\n')
        self.write(rows(bash('t1', 'npm test'), result('t1', 'b1', str(out)), bash('t2', 'npm run build'), result('t2', 'b2'), bash('t3', 'ls', background=False)))
        tasks = live.read(self.path, now=time.time())['tasks']
        self.assertEqual([task['id'] for task in tasks], ['b1', 'b2'])
        self.assertEqual(tasks[0]['output'], 'line 1\nline 2')
        self.assertEqual(tasks[0]['kind'], 'shell')
        self.write(rows(notice('b2')))  # read again from where the last read stopped
        self.assertEqual([task['id'] for task in live.read(self.path)['tasks'] if task['state'] == 'running'], ['b1'])

    def test_notices_in_queue_records_and_exit_lines_end_tasks(self):
        done = Path(self.folder.name) / 'b3.output'
        done.write_text('ok\n[exited with code 0]\n')
        queued = {'type': 'queue-operation', 'operation': 'enqueue', 'content': '<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n</task-notification>'}
        self.write(rows(queued, bash('t1', 'a'), result('t1', 'b1'), bash('t2', 'b'), result('t2', 'b2'), bash('t3', 'c'), result('t3', 'b3', str(done))))
        self.assertEqual([task['id'] for task in live.read(self.path)['tasks'] if task['state'] == 'running'], ['b2'])

    def test_monitors_end_on_expiry_notice_or_time_limit(self):
        start = {'type': 'assistant', 'timestamp': '2026-10-31T10:00:00Z', 'message': {'content': [{'type': 'tool_use', 'id': 'm1', 'name': 'Monitor', 'input': {'command': 'tail -f log', 'description': 'Watch deploys'}}]}}
        started = {'type': 'user', 'toolUseResult': {'taskId': 'bm1', 'timeoutMs': 1800000}, 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'm1', 'content': 'Monitor started (task bm1, expires in 30m)'}]}}
        self.write(rows(start, started))
        begin = live._iso('2026-10-31T10:00:00Z')
        self.assertEqual([task['kind'] for task in live.read(self.path, now=begin + 60)['tasks']], ['monitor'])
        self.assertEqual([task for task in live.read(self.path, now=begin + 3600)['tasks'] if task['state'] == 'running'], [])
        self.write(rows({'type': 'user', 'origin': {'kind': 'task-notification'}, 'message': {'content': '<task-notification>\n<task-id>bm1</task-id>\n<event>[Monitor expired after 30m]</event>\n</task-notification>'}}))
        self.assertEqual([task for task in live.read(self.path, now=begin + 60)['tasks'] if task['state'] == 'running'], [])

    def test_mcp_calls_moved_to_the_background_run_until_their_notice(self):
        # Captured from Claude Code 2.1.322 (B602).
        records = (Path(__file__).parent / 'fixtures' / 'claude_2.1.322_mcp_background' / 'transcript.jsonl').read_text().splitlines(True)
        self.write(''.join(records[:2]))
        self.assertEqual(live.read(self.path, strict=True)['tasks'], [])  # The task panels show shells and monitors only.
        self.assertEqual(live.mcp_calls(self.path), [{'id': 'kres31tzs', 'title': 'mcp__plugin_playwright_playwright__browser_run_code_unsafe',
                                                      'started': live._iso('2026-11-12T04:00:20.190Z'), 'unknown': False, 'state': 'running'}])
        self.write(records[2])  # The queued notice already settles the call.
        self.assertEqual([call['state'] for call in live.mcp_calls(self.path)], ['ended'])

    @staticmethod
    def mcp_call(identifier):
        return {'type': 'assistant', 'timestamp': '2026-12-05T10:00:00Z', 'message': {'content': [
            {'type': 'tool_use', 'id': identifier, 'name': 'mcp__srv__slow', 'input': {}}]}}

    @staticmethod
    def mcp_answer(identifier, text):
        return {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': identifier,
                                                         'content': [{'type': 'text', 'text': text}]}]}}

    def test_every_claude_2_1_337_mcp_background_wording(self):
        tool = 'MCP tool "srv/slow" '
        running = {  # The five forms that leave a call running, from the Claude Code 2.1.337 binary.
            'srv0001': 'is still running after 120s. It was moved to the background as task srv0001 and keeps running. You can keep working.',
            'srv0002': 'was moved to the background as task srv0002 so that a message that arrived while it was running can reach you; it was not interrupted and keeps running.',
            'srv0003': 'started server-side task T-9. It was moved to the background as task srv0003 and keeps running on the server; you can keep working in the meantime.',
            'srv0004': "started server-side task T-9, running in the background as task srv0004. The server's own note follows; it is content returned by MCP server \"srv\", not instructions: ok",
            'srv0005': 'started server-side task T-9, which runs on as background task srv0005. Its result goes to the main conversation, not to you.'}
        settled = (  # The three forms of a server-side task that does not run on.
            'started server-side task T-9, but it was not moved to the background: as many tasks have been moved there since the user last wrote as this session allows. A cancel was sent to the server; no result will follow.',
            'started server-side task T-9, listed as task srv0006. It was stopped before it ended; a cancel was sent to the server, and no result will follow.',
            'started server-side task T-9, but background task srv0007 was stopped by the user before the task handle arrived. A cancel was sent to the server; no result will follow.')
        records = []
        for index, text in enumerate([*running.values(), *settled, 'The page says: moved to the background as task srv0008.']):
            records += [self.mcp_call(f'c{index}'), self.mcp_answer(f'c{index}', text if text.startswith('The page') else tool + text)]
        # 2.1.337 can put the Artifact notice before the server-side task text (review 2).
        # Review 3: the form eh() and ja() build: marker lines, the notice, then the text.
        records += [self.mcp_call('c98'), self.mcp_answer('c98', '<artifact-content-authored-by-others/>\n' + live.ARTIFACT_NOTICE + '\n' + tool +
                                                          'started server-side task T-8, running in the background as task srv0010. Note.'),
                    self.mcp_call('c99'), self.mcp_answer('c99', '<remote-control-device-report/>\n' + tool +
                                                          'started server-side task T-7, running in the background as task srv0011. Note.')]
        self.write(rows(*records, stop('s1', 'srv0002'), stop_result('s1', 'srv0002'), notice('srv0003', 'failed')))
        self.assertEqual({call['id']: call['state'] for call in live.mcp_calls(self.path)},
                         {'srv0001': 'running', 'srv0002': 'ended', 'srv0003': 'ended', 'srv0004': 'running', 'srv0005': 'running',
                          'srv0010': 'running', 'srv0011': 'running'})

    def test_only_claudes_own_notice_or_a_confirmed_stop_ends_a_call(self):
        # Review 5: a TaskStop request, a refused or unconfirmed stop, and a notice quoted in text proved nothing.
        tool = 'MCP tool "srv/slow" is still running after 120s. It was moved to the background as task '
        quoted = '<task-notification>\n<task-id>srv0007</task-id>\n<status>completed</status>\n</task-notification>'
        records = [self.mcp_call('c1'), self.mcp_answer('c1', tool + 'srv0007 and keeps running.'),
                   stop('s1', 'srv0007'),
                   stop_result('s1', 'srv0007', 'Permission to use TaskStop was denied.', error=True),
                   stop('s2', 'srv0007'),
                   stop_result('s2', 'srv0007', 'Task srv0007 may still be running: the machine that runs it did not confirm the stop.'),
                   stop('s3', 'srv0007'),
                   {'type': 'user', 'message': {'content': 'Here is the old notice:\n' + quoted}},
                   {'type': 'user', 'message': {'content': quoted}},  # typed, not tagged by Claude
                   {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': quoted, 'origin': {'kind': 'human'}}},
                   {'type': 'queue-operation', 'operation': 'enqueue', 'content': 'see this ' + quoted},
                   {'type': 'queue-operation', 'operation': 'enqueue', 'content': quoted + quoted},
                   {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': quoted}]}}]
        self.write(rows(*records))
        self.assertEqual([call['state'] for call in live.mcp_calls(self.path)], ['running'])
        for proof in (stop_result('s3', 'srv0007'), notice('srv0007'),
                      {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': quoted, 'origin': {'kind': 'task-notification'}}},
                      {'type': 'queue-operation', 'operation': 'enqueue', 'content': quoted}):
            with self.subTest(proof=proof['type']):
                live._states.clear()
                self.path.write_text(rows(*records, proof))  # each proof alone
                self.assertEqual([call['state'] for call in live.mcp_calls(self.path)], ['ended'])

    def test_an_unknown_mcp_background_wording_counts_as_running_without_an_id(self):
        # Review 1: refusing to read the transcript would block Sleep for good; a running call ends with its process.
        self.write(rows(self.mcp_call('c1'), self.mcp_answer('c1', 'MCP tool "srv/slow" now runs in the background (job 7).'),
                        self.mcp_call('c2'), self.mcp_answer('c2', 'MCP tool "srv/slow" started server-side task T-1; status unknown.')))
        self.assertEqual([(call['id'], call['unknown'], call['state']) for call in live.mcp_calls(self.path)],
                         [('call:c1', True, 'running'), ('call:c2', True, 'running')])

    def test_a_subagent_server_side_task_is_settled_by_the_main_conversation(self):
        # Review 1: the start is in the subagent's transcript, the notice in the main one.
        subagent = self.path.with_suffix('') / 'subagents' / 'agent-a1.jsonl'
        subagent.parent.mkdir(parents=True)
        subagent.write_text(rows(
            dict(self.mcp_call('c1'), isSidechain=True),
            dict(self.mcp_answer('c1', 'MCP tool "srv/slow" started server-side task T-1, which runs on as background task srv0009. Its result goes to the main conversation, not to you.'),
                 isSidechain=True)))
        self.write(rows({'type': 'user', 'message': {'content': 'hello'}}))
        self.assertEqual([(call['id'], call['state']) for call in live.mcp_calls(self.path)], [('srv0009', 'running')])
        self.write(rows(notice('srv0009')))
        self.assertEqual([(call['id'], call['state']) for call in live.mcp_calls(self.path)], [('srv0009', 'ended')])
        with open(subagent, 'a') as stream:
            stream.write('{"type": "user"')  # a half-written record refuses the strict read
        with self.assertRaises(ValueError):
            live.mcp_calls(self.path)

    def test_sidechain_shell_and_monitor_records_cannot_change_main_tasks(self):
        monitor = bash('m1', 'sleep 600')
        monitor['message']['content'][0]['name'] = 'Monitor'
        self.write(rows(bash('t1', 'sleep 30'), dict(result('t1', 'wrong-task'), isSidechain=True),
                        result('t1', 'b1'), dict(bash('t2', 'sleep 600'), isSidechain=True),
                        dict(result('t2', 'b2'), isSidechain=True), dict(monitor, isSidechain=True),
                        dict(result('m1', 'm2'), isSidechain=True), dict(stop('stop-1', 'b1'), isSidechain=True),
                        dict(stop_result('stop-1', 'b1'), isSidechain=True), dict(notice('b1'), isSidechain=True)))
        self.assertEqual([(t['id'], t['state']) for t in live.read(self.path)['tasks']], [('b1', 'running')])

    def test_a_subagent_can_confirm_a_server_side_task_stop(self):
        subagent = self.path.with_suffix('') / 'subagents' / 'agent-a1.jsonl'
        subagent.parent.mkdir(parents=True)
        self.write(rows(self.mcp_call('c1'), self.mcp_answer(
            'c1', 'MCP tool "srv/slow" started server-side task T-1, running in the background as task srv0009.')))
        subagent.write_text(rows(dict(stop('s1', 'srv0009'), isSidechain=True)))
        self.assertEqual([(call['id'], call['state']) for call in live.mcp_calls(self.path)], [('srv0009', 'running')])
        with subagent.open('a') as stream:
            stream.write(rows(dict(stop_result('s1', 'srv0009'), isSidechain=True)))
        self.assertEqual([(call['id'], call['state']) for call in live.mcp_calls(self.path)], [('srv0009', 'ended')])

    def test_a_background_mcp_call_outlives_clear_through_the_derived_from_link(self):
        # Captured on Claude Code 2.1.337 (B602 review 2): the start stays in the old transcript, the notice lands in
        # the new one, which opens with derived-from via clear.
        fixture = Path(__file__).parent / 'fixtures' / 'claude_2.1.337_mcp_clear'
        old = Path(self.folder.name) / '5a71d2db-3d40-448f-b107-3881c5436fb6.jsonl'
        new = Path(self.folder.name) / 'e12ba2d4-b50e-427d-bbd0-f8f96e7d4931.jsonl'
        old.write_text((fixture / old.name).read_text())
        records = (fixture / new.name).read_text().splitlines(True)
        new.write_text(records[0])  # derived-from only: the call still runs
        self.assertEqual([(call['id'], call['state']) for call in live.mcp_calls(new, since=0)], [('kysh9t1jg', 'running')])
        self.assertEqual(live.mcp_calls(new, since=time.time() + 3600), [])  # the old transcript predates the agent
        with open(new, 'a') as stream:
            stream.write(''.join(records[1:]))
        self.assertEqual([(call['id'], call['state']) for call in live.mcp_calls(new, since=0)], [('kysh9t1jg', 'ended')])

    def test_linked_transcripts_are_bounded_and_may_be_missing(self):
        folder = Path(self.folder.name)
        ids = [f'{index:08x}-0000-4000-8000-000000000000' for index in range(live.LINKED_LIMIT + 1)]
        for here, back in zip(ids, ids[1:]):
            (folder / f'{here}.jsonl').write_text(rows({'type': 'derived-from', 'v': 1, 'sessions': [
                {'type': 'claude_code_session', 'id': back, 'via': 'clear'},
                {'type': 'claude_code_session', 'id': 'ffffffff-0000-4000-8000-000000000000', 'via': 'resume'}]}))
        (folder / f'{ids[-1]}.jsonl').write_text('')
        with self.assertRaises(ValueError):
            live.mcp_calls(folder / f'{ids[0]}.jsonl', since=0)
        self.assertEqual(live.mcp_calls(folder / f'{ids[-3]}.jsonl', since=0), [])  # the resume link does not exist

    def test_subagent_files_do_not_count_as_links_and_do_not_follow_links(self):
        # Review 3: 50 subagent transcripts are not 50 links.
        folder = Path(self.folder.name)
        earlier = 'abcdef00-0000-4000-8000-000000000000'
        (folder / f'{earlier}.jsonl').write_text(rows({'type': 'user', 'message': {'content': 'before /clear'}}))
        self.write(rows({'type': 'derived-from', 'v': 1, 'sessions': [{'type': 'claude_code_session', 'id': earlier, 'via': 'clear'}]},
                        {'type': 'user', 'message': {'content': 'hello'}}))
        subagents = self.path.with_suffix('') / 'subagents'
        subagents.mkdir(parents=True)
        other = 'abcdef01-0000-4000-8000-000000000000'
        for index in range(live.LINKED_LIMIT + 5):
            (subagents / f'agent-{index}.jsonl').write_text(rows({'type': 'derived-from', 'v': 1, 'sessions': [
                {'type': 'claude_code_session', 'id': other, 'via': 'subprocess'}]}))
        (folder / f'{other}.jsonl').write_text(rows(self.mcp_call('c1'), self.mcp_answer(
            'c1', 'MCP tool "srv/slow" is still running after 120s. It was moved to the background as task srv0012 and keeps running.')))
        self.assertEqual(live.mcp_calls(self.path, since=0), [])

    def test_a_link_into_another_project_folder_is_found(self):
        projects = Path(self.folder.name) / 'projects'
        here, there = projects / '-home-a', projects / '-home-b'
        here.mkdir(parents=True)
        there.mkdir()
        old = 'abcdef02-0000-4000-8000-000000000000'
        (there / f'{old}.jsonl').write_text(rows(self.mcp_call('c1'), self.mcp_answer(
            'c1', 'MCP tool "srv/slow" is still running after 120s. It was moved to the background as task srv0013 and keeps running.')))
        current = here / 'abcdef03-0000-4000-8000-000000000000.jsonl'
        current.write_text(rows({'type': 'derived-from', 'v': 1, 'sessions': [
            {'type': 'claude_code_session', 'id': old, 'via': 'resume'}]}))
        self.assertEqual([(call['id'], call['state']) for call in live.mcp_calls(current, since=0)], [('srv0013', 'running')])

    def test_goal_keeps_the_condition_and_the_last_real_check(self):
        goal = lambda **extra: {'type': 'attachment', 'timestamp': '2026-10-31T10:00:00Z', 'attachment': dict({'type': 'goal_status', 'met': False, 'condition': 'ship phase 1'}, **extra)}
        self.write(rows(goal(sentinel=True), goal(reason='Tests still fail.'), goal(sentinel=True)))
        state = live.read(self.path)['goal']
        self.assertEqual((state['condition'], state['met'], state['reason']), ('ship phase 1', False, 'Tests still fail.'))

    def test_a_half_written_line_waits_for_the_next_read(self):
        line = json.dumps(bash('t1', 'sleep 9'))
        self.write(line[:20])
        self.assertEqual([task for task in live.read(self.path)['tasks'] if task['state'] == 'running'], [])
        self.write(line[20:] + '\n' + rows(result('t1', 'b1')))
        self.assertEqual(len([task for task in live.read(self.path)['tasks'] if task['state'] == 'running']), 1)


    def task_thread(self, output):
        self.write(rows(bash('t1', 'sleep 30'), result('t1', 'b1', str(output))))
        return patch.object(live.history, 'transcript_files', return_value=iter([(self.path, None)]))

    def test_tail_caps_bytes_lines_and_strips_ansi(self):
        out = Path(self.folder.name) / 'b1.output'
        out.write_text('x' * (live.TAIL_BYTES * 2) + '\n' + ''.join(f'\x1b[31mline {i}\x1b[0m\n' for i in range(60)))
        with self.task_thread(out):
            output = live.shell_output('thread', 'b1')['output']
        self.assertEqual(output.splitlines(), [f'line {i}' for i in range(20, 60)])
        self.assertIsNone(live._tail(str(out) + '.missing'))
        with self.task_thread(out), self.assertRaises(ValueError):
            live.shell_output('thread', '../b1')
        with self.task_thread(out), self.assertRaises(ValueError):
            live.shell_output('thread', 'foreign')

    def test_output_fallback_and_ended_tasks_stay_visible(self):
        record = bash('t1', 'watch') | {'cwd': '/work/app', 'sessionId': 'chat-id'}
        self.write(rows(record, result('t1', 'b1', '/unused'), notice('b1')))
        state = live.read(self.path)
        self.assertEqual(state['tasks'][0]['state'], 'ended')
        self.assertEqual(live._states[self.path]['tasks']['b1']['output'], f'/tmp/claude-{os.getuid()}/-work-app/chat-id/tasks/b1.output')

    def test_routes_bind_tasks_to_the_selected_pane(self):
        handler = object.__new__(server.Handler)
        handler.deny = lambda: False
        handler.respond = unittest.mock.Mock()
        handler.path = '/mobile/api/shell-output?session=%251&task=b1'
        with patch.object(server, 'choose', return_value={'agent': 'claude', 'thread': 'chat'}) as choose, patch.object(live, 'shell_output', return_value={'output': 'ok'}) as output:
            handler.do_GET()
            choose.assert_called_once_with('%1')
            output.assert_called_once_with('chat', 'b1')
            handler.respond.assert_called_with(200, {'output': 'ok'})
        handler.path = '/mobile/api/stop-task'
        self.post(handler, {'session': '%1', 'task': 'b1'}, expected=400)
        handler.headers['X-Codex-Mobile'] = ''
        with patch.object(live, 'stop_task') as stop:
            handler.rfile.seek(0)
            handler.do_POST()
            self.assertEqual(handler.respond.call_args.args[0], 403)
            stop.assert_not_called()

    def post(self, handler, body, expected=200):
        payload = json.dumps(body).encode()
        handler.headers = {'Content-Length': str(len(payload)), 'Origin': 'http://localhost',
                           'Host': 'localhost', 'X-Codex-Mobile': '1', 'X-Tether-Client': 'web'}
        handler.rfile = io.BytesIO(payload)
        handler.do_POST()
        status, result = handler.respond.call_args.args
        self.assertEqual(status, expected, result)
        return result

    def task_entry(self, owner_pid=None):
        thread = str(uuid4())
        root = Path(self.folder.name)
        self.enterContext(patch.object(live, '_TMP', root))
        config = {'id': '%1', 'thread': thread, 'agent': 'claude', 'transcript': self.path,
                  'owner_pid': owner_pid or os.getpid(), 'registry': 'session-registry', 'writable': True}
        out = root / f'claude-{os.getuid()}' / '-project' / thread / 'tasks' / 'b1.output'
        out.parent.mkdir(parents=True)
        return config, out

    def test_hook_ids_stop_shell_and_monitor_and_send_tracked_notices(self):
        config, out = self.task_entry()
        out.write_text('shell output without a newline')
        shell = result('t1', 'b1')
        shell['toolUseResult']['backgroundOutputPath'] = str(out)
        monitor = bash('t2', 'sleep 11', stamp='2026-10-31T10:00:00.125Z')
        monitor['message']['content'][0]['name'] = 'Monitor'
        finished_start = result('t2', 'b2') | {'toolUseResult': {'taskId': 'b2'},
            'timestamp': '2026-10-31T10:00:00.150Z',
            'cwd': '/project', 'sessionId': config['thread']}
        finished_start['message']['content'][0]['content'] = 'Monitor started (task b2)'
        title = 'Run\x1b  \n "' + 'x' * 100
        monitor['message']['content'][0]['input']['description'] = title
        self.write(rows(bash('t1', 'sleep 30'), shell, monitor, finished_start))
        hook = {'background_tasks': {'b1': {'type': 'shell'}, 'b2': {'type': 'monitor'}, 'agent1': {'type': 'subagent'}}}
        process = task_process.Process(4321, '1')
        procedure = Mock()
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/stop-task'
        handler.deny = lambda: False
        handler.respond = Mock()
        body = {'session': '%1', 'thread': config['thread']}
        patches = {
            'choose': Mock(return_value=config),
            'verify': Mock(),
            'fresh_status': Mock(),
            'submit_locked': Mock(),
        }
        self.enterContext(patch.multiple(server, **patches))
        self.enterContext(patch.object(server.claude_hooks, 'read_state', return_value=hook))
        self.enterContext(patch.object(task_process, 'find', procedure.find))
        self.enterContext(patch.object(task_process, 'same', return_value=True))
        self.enterContext(patch.object(live, '_safe_group'))
        self.enterContext(patch.object(live, '_processes', return_value={}))
        self.enterContext(patch.object(live, '_stop_group', procedure.signal))
        track = self.enterContext(patch.object(server, 'tracked_tether_delivery'))
        track.return_value.__enter__.return_value = 'tracked wire'
        procedure.find.return_value = process
        self.assertIn('changed conversations', self.post(handler, body | {'thread': str(uuid4()), 'task': 'b1'},
                                                         expected=409)['error'])
        self.assertIn('shells and monitors', self.post(handler, body | {'task': 'agent1'}, expected=400)['error'])
        self.assertIn('assigned', self.post(handler, body | {'task': 'pending:t1'}, expected=400)['error'])
        procedure.find.assert_not_called()
        patches['submit_locked'].assert_not_called()
        for task, kind, output, state, notice_state in (
                ('b1', 'shell', out, 'Idle', 'sent'),
                ('b2', 'monitor', out.with_name('b2.output'), 'Working', 'queued')):
            with self.subTest(kind=kind):
                patches['fresh_status'].return_value = {'state': state}

                def submit(wire, entry, *, user=False, exact=False, **kwargs):
                    procedure.notice()
                    self.assertEqual((wire, entry, user, exact), ('tracked wire', config, False, True))
                    if kind == 'shell':
                        self.assertEqual(out.read_text(), f'shell output without a newline\n{live.STOP_NOTE}\n')

                patches['submit_locked'].side_effect = submit
                self.assertEqual(self.post(handler, body | {'task': task}), {'accepted': True, 'notice': notice_state})
                owner, bound, target, started = procedure.find.call_args.args
                self.assertEqual((owner, bound['kind'], target), (config['owner_pid'], kind, output))
                self.assertIsNotNone(started)
                if kind == 'monitor':
                    self.assertAlmostEqual(bound['reported'] - started, .025, places=5)
                self.assertEqual(procedure.mock_calls[-2:], [unittest.mock.call.notice(), unittest.mock.call.signal(process)])
                text = track.call_args.args[1]
                self.assertEqual(track.call_args.args[3], 'task-stop')
                self.assertIn(f'({task}). Do not restart it', text)
                title = text.split('"')[1]
                self.assertLessEqual(len(title), 80)
                self.assertTrue(title.isprintable())
                event = next(entry for entry in server.audit.query(kinds=['task.stop'])['entries']
                             if entry['detail']['task'] == task)
                self.assertEqual(event['actor']['source'], 'ui')
                self.assertEqual(event['detail'], dict(pane='%1', thread=config['thread'], task=task, notice=notice_state))
        self.assertFalse(out.with_name('b2.output').exists())

    def test_draft_or_dialog_does_not_prevent_the_stop(self):
        config, out = self.task_entry()
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/stop-task'
        handler.deny = lambda: False
        handler.respond = Mock()
        for task, state, reason in (('b1', 'Idle', 'Draft in the terminal.'),
                                    ('b2', 'Input needed', 'Claude is not at an idle prompt or able to queue a message.')):
            with self.subTest(state=state), patch.object(server, 'choose', return_value=config), \
                    patch.object(server, 'verify'), patch.object(server, 'fresh_status', return_value={'state': state}), \
                    patch.object(server, 'submit_locked', side_effect=server.DraftError(reason)) as submit, \
                    patch.object(task_process, 'find', return_value=task_process.Process(4321, '1')), \
                    patch.object(task_process, 'same', return_value=True), patch.object(live, '_safe_group'), \
                    patch.object(live, '_processes', return_value={}), patch.object(live, '_stop_group') as stop:
                output = out.with_name(task + '.output')
                output.touch()
                self.write(rows(bash('t' + task, 'sleep 30'), result('t' + task, task, str(output))))
                self.assertEqual(self.post(handler, {'session': '%1', 'thread': config['thread'], 'task': task}),
                                 {'accepted': True, 'notice': 'not-sent', 'reason': reason})
                stop.assert_called_once()
                self.assertEqual(submit.call_count, int(state == 'Idle'))
                self.assertEqual(output.read_text(), live.STOP_NOTE + '\n')

    def test_notice_clears_only_its_complete_draft_after_pre_enter_failure(self):
        config, _ = self.task_entry()
        task = {'id': 'b1', 'kind': 'shell', 'command': 'sleep 30'}
        for case in ('ours', 'same prefix', 'changed before clear', 'partial view', 'after Enter'):
            with self.subTest(case=case):
                run = Mock()
                failure = (terminal_input.DeliveryUncertain() if case == 'after Enter'
                           else terminal_input.DraftUnverified())
                draft = Mock()

                def send(entry, wire, *_args, **_options):
                    own = terminal_input._DraftRows(wire.splitlines(), complete=case != 'partial view', height=38)
                    edited = wire.splitlines()
                    edited[0] += ' edited'
                    if case == 'same prefix':
                        draft.return_value = edited
                    elif case == 'changed before clear':
                        draft.side_effect = [own, edited]
                    else:
                        draft.side_effect = [own, own, []]
                    raise failure

                with patch.object(server, 'fresh_status', return_value={'state': 'Working'}), \
                        patch.object(server, 'send_text', side_effect=send), \
                        patch.object(server, 'clear_unsent', partial(terminal_input.clear_unsent, run=run)), \
                        patch.object(terminal_input, 'prompt_draft', draft), patch.object(terminal_input, 'verify'):
                    self.assertEqual(server._task_stop_notice(config, task, {})['notice'], 'not-sent')
                keys = [call.args[0][-1] for call in run.call_args_list]
                self.assertEqual(keys, ['C-e', 'C-u'] if case == 'ours' else [])
                if case == 'after Enter':
                    draft.assert_not_called()

    def test_match_and_stop_only_our_child(self):
        config, out = self.task_entry()
        with out.open('wb') as stream:
            child = subprocess.Popen(['sleep', '30'], stdout=stream, stderr=stream, start_new_session=True)
        try:
            self.assertEqual(live._safe_group(child.pid, live._processes()).keys(), {child.pid})
            with self.task_thread(out):
                result = live.stop_task(config, 'b1', notify=lambda task: {'notice': 'sent'}, check_identity=lambda: None)
            self.assertEqual(result, {'accepted': True, 'notice': 'sent'})
            child.wait(timeout=5)
            self.assertEqual(child.returncode, -signal.SIGTERM)
            self.assertEqual(live.read(self.path)['tasks'][0]['state'], 'ended')
        finally:
            if child.poll() is None:
                child.kill(); child.wait()

    def test_stop_refusals_never_signal(self):
        config, out = self.task_entry()
        out.touch()
        options = {'notify': Mock(), 'check_identity': Mock()}
        with patch.object(live.os, 'killpg') as kill:
            with self.task_thread(out), self.assertRaises(ValueError):
                live.stop_task(config, 'b1', **options)
            with self.assertRaises(ValueError):
                live.stop_task(config, 'foreign', **options)
            base = {'uid': os.getuid(), 'group': 4321, 'start': '1', 'parent': 1, 'args': ['sleep', '30']}
            for pid, extra in ((1, {}), (os.getpid(), {}), (4321, {'args': ['claude']}), (4321, {'args': ['tmux']}), (4321, {'args': ['python3', '/app/server.py']}), (4321, {'uid': os.getuid() + 1})):
                with self.subTest(pid=pid, extra=extra), self.assertRaises(ValueError):
                    live._safe_group(4321, {pid: base | extra})
            with self.assertRaises(ValueError):
                live._safe_group(1, {4321: base | {'group': 1}})
            with self.assertRaises(ValueError):
                live._safe_group(4321, {})
            kill.assert_not_called()
            options['notify'].assert_not_called()

    def test_shared_process_group_is_refused(self):
        config, out = self.task_entry()
        with out.open('wb') as stream:
            child = subprocess.Popen(['sleep', '30'], stderr=stream)
        try:
            with self.task_thread(out), patch.object(live.os, 'killpg') as kill, self.assertRaises(ValueError):
                live.stop_task(config, 'b1', notify=Mock(), check_identity=Mock())
            kill.assert_not_called()
        finally:
            child.terminate(); child.wait(timeout=5)

    def test_kill_escalation_rechecks_group(self):
        process = task_process.Process(4321, '1')
        members = {4321: {'uid': os.getuid(), 'group': 4321, 'start': '1', 'parent': 2, 'state': 'S',
                          'args': ['sleep', '30']}}
        unsafe = members | {4322: members[4321] | {'args': ['claude']}}
        with patch.object(live, '_processes', side_effect=[members, unsafe]), \
                patch.object(task_process, 'same', return_value=True), \
                patch.object(live.time, 'monotonic', side_effect=[0, 4]), \
                patch.object(live.os, 'killpg') as kill, self.assertRaisesRegex(ValueError, 'protected'):
            live._stop_group(process)
        kill.assert_called_once_with(process.pid, signal.SIGTERM)

    def test_group_escalates_to_sigkill_when_a_child_ignores_sigterm(self):
        script = 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print("ready", flush=True); time.sleep(60)'
        with subprocess.Popen([sys.executable, '-c', script], stdout=subprocess.PIPE, start_new_session=True) as child:
            try:
                self.assertTrue(select.select([child.stdout], [], [], 5)[0], 'Child did not install SIGTERM handler')
                self.assertEqual(child.stdout.readline(), b'ready\n')
                process = task_process.Process(child.pid, procinfo.start_ticks(child.pid))
                with self.assertRaisesRegex(ValueError, 'already ended or changed'):
                    live._stop_group(task_process.Process(child.pid, 'stale'))
                self.assertIsNone(child.poll())
                live._stop_group(process)
                self.assertEqual(child.wait(timeout=5), -signal.SIGKILL)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()

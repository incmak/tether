"""Turn durations come from native transcript records, including late completions."""
import unittest_isolated  # noqa: F401
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import server


START = '2026-12-04T13:21:17.479Z'
END = '2026-12-04T13:21:19.034Z'
TASK_NOTICE = '<task-notification><summary>Background job finished</summary></task-notification>'
FAILED_TURNS = Path(__file__).parent / 'fixtures' / 'coordinator_failed'
THREAD = '00000000-0000-4000-8000-000000000001'


def codex_event(kind, turn='root', stamp=START, **fields):
    return dict(type='event_msg', timestamp=stamp, payload=dict(type=kind, turn_id=turn, **fields))


def codex_text(role, text, *, phase=None):
    payload = dict(type='message', role=role, content=[
        dict(type='input_text' if role == 'user' else 'output_text', text=text),
    ])
    if phase is not None:
        payload['phase'] = phase
    return dict(type='response_item', timestamp=START, payload=payload)


def claude_msg(role, content, *, stop_reason=None, **fields):
    return dict(type=role, timestamp=START, isSidechain=False,
                message=dict(role=role, content=content, stop_reason=stop_reason), **fields)


def claude_end(duration, *, sidechain=False):
    return dict(type='system', subtype='turn_duration', durationMs=duration, timestamp=END, isSidechain=sidechain)


def claude_attachment(kind, **fields):
    return dict(type='attachment', timestamp=START, isSidechain=False, attachment=dict(type=kind, **fields))


CODEX_TOOL = dict(type='response_item', timestamp=START,
                  payload=dict(type='function_call', name='exec_command', call_id='call', arguments='{}'))
CLAUDE_TOOL = claude_msg('assistant', [dict(type='tool_use', name='Bash', id='call', input={'command': 'true'})])
CLAUDE_RESULT = claude_msg('user', [dict(type='tool_result', tool_use_id='call', content='')])


class WorkedDurationTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(server, 'capture', return_value=''))
        self.enterContext(patch.object(server, 'capture_screen', return_value=''))

    def entry(self, agent, name='chat'):
        return dict(agent=agent, id='%fixture', thread=name, writable=True,
                    transcript=self.folder / f'{agent}-{name}.jsonl')

    def append(self, entry, *records):
        with entry['transcript'].open('a') as stream:
            for record in records:
                stream.write(json.dumps(record) + '\n')

    def assert_worked(self, entry, expected):
        messages = server.snapshot(entry)['messages']
        self.assertEqual({row['text']: row['worked_ms'] for row in messages if 'worked_ms' in row}, expected)

    def test_last_turn_rejects_codex_completion_with_error(self):
        entry = self.entry('codex', THREAD)
        entry['codex_binding'] = 'open'
        fixture = FAILED_TURNS / 'codex_task_complete.jsonl'
        start, done, next_start, failed = map(json.loads, fixture.read_text().splitlines())
        done['payload']['error'] = None
        self.append(entry, start, codex_text('user', 'First task'), codex_text('assistant', 'Done.'), done)
        self.assertEqual(server.last_turn(entry).get('text', ''), 'Done.')
        self.append(entry, next_start, codex_text('user', 'Second task'),
                    codex_text('assistant', 'Partial reply.', phase='final_answer'), failed)
        self.assertEqual(server.last_turn(entry).get('text', ''), '')
        self.assert_worked(entry, {'Done.': 1000, 'Partial reply.': 3796})

    def test_last_turn_rejects_claude_error_followed_by_duration(self):
        entry = self.entry('claude', THREAD)
        entry['registry'] = 'fixture'
        for subtype, message in (('api_error', 'Overloaded'), ('error', 'Too many requests')):
            with self.subTest(subtype=subtype):
                self.append(entry, claude_msg('user', 'Check this'),
                            claude_msg('assistant', 'Partial reply.'),
                            dict(type='system', subtype=subtype, message=message), claude_end(20))
                self.assertEqual(server.last_turn(entry).get('text', ''), '')

    def test_last_turn_accepts_claude_reply_before_trailing_system_notices(self):
        entry = dict(self.entry('claude', THREAD), registry='fixture')
        completed = (FAILED_TURNS / 'claude_idle_notice.jsonl').read_bytes().splitlines(keepends=True)[:3]
        entry['transcript'].write_bytes(b''.join(completed))
        for subtype in ('informational', 'away_summary'):
            with self.subTest(subtype=subtype):
                self.append(entry, dict(type='system', subtype=subtype, content=f'Trailing {subtype}.'))
                self.assertEqual(server.last_turn(entry).get('text', ''), 'First result.')

        # A hook notice with the same text as an informational notice still blocks completion.
        self.append(entry, claude_attachment('hook_blocking_error', hookName='Stop',
                                             blockingError='Trailing away_summary.'))
        self.assertEqual(server.last_turn(entry).get('text', ''), '')

    def test_last_turn_rejects_native_interrupt_records(self):
        codex = dict(self.entry('codex', THREAD), codex_binding='open')
        _, _, start, aborted = map(json.loads, (FAILED_TURNS / 'codex.jsonl').read_text().splitlines())
        self.append(codex, start, codex_text('user', 'Check this'),
                    codex_text('assistant', 'Partial reply.', phase='final_answer'), aborted)
        notice = server.snapshot(codex)['messages'][-1]
        self.assertEqual((notice['kind'], notice.get('title'), notice['text']), ('notice', None, 'Turn interrupted.'))
        self.assertEqual(server.last_turn(codex).get('text', ''), '')

        claude = dict(self.entry('claude', THREAD), registry='fixture')
        interrupted = (FAILED_TURNS / 'claude_interrupt_shell.jsonl').read_bytes().splitlines(keepends=True)[:7]
        claude['transcript'].write_bytes(b''.join(interrupted))
        row = server.snapshot(claude)['messages'][-1]
        self.assertEqual((row['role'], row.get('kind'), row.get('title')), ('user', None, None))
        self.assertEqual(row['text'], '[Request interrupted by user]')
        self.assertEqual(server.last_turn(claude).get('text', ''), '')

    def test_normal_turn_with_tools_marks_only_the_last_reply(self):
        codex = self.entry('codex')
        self.append(codex, codex_event('task_started'), codex_text('user', 'Run the check'),
                    codex_text('assistant', 'Starting', phase='commentary'), CODEX_TOOL,
                    codex_text('assistant', 'Check passed', phase='final_answer'),
                    codex_event('task_complete', root_turn_id='root', stamp=END, duration_ms=114691))
        self.assert_worked(codex, {'Check passed': 114691})

        claude = self.entry('claude')
        self.append(claude, claude_msg('user', 'Run the check'), claude_msg('assistant', 'Starting'),
                    CLAUDE_TOOL, CLAUDE_RESULT, claude_msg('assistant', 'Check passed', stop_reason='end_turn'),
                    claude_end(6367863))
        self.assert_worked(claude, {'Check passed': 6367863})

    def test_mid_turn_steer_and_queued_prompt_mark_the_reply_after_delivery(self):
        codex = self.entry('codex')
        self.append(codex, codex_event('task_started'), codex_text('user', 'Check the build'),
                    codex_text('assistant', 'Starting', phase='commentary'), CODEX_TOOL,
                    codex_text('user', 'Also check the tests'), CODEX_TOOL,
                    codex_text('assistant', 'Both passed', phase='final_answer'),
                    codex_event('task_complete', stamp=END, duration_ms=114691))
        self.assert_worked(codex, {'Both passed': 114691})

        claude = self.entry('claude')
        self.append(claude, claude_msg('user', 'Check the build'), claude_msg('assistant', 'Starting'),
                    CLAUDE_TOOL, CLAUDE_RESULT, claude_attachment('queued_command', prompt='Also check the tests'),
                    claude_msg('assistant', 'Both passed', stop_reason='end_turn'), claude_end(1128176))
        self.assert_worked(claude, {'Both passed': 1128176})

    def test_promptless_turn_with_no_reply_cannot_use_the_previous_turns_reply(self):
        codex = self.entry('codex')
        self.append(codex, codex_event('task_started'), codex_text('user', 'First task'),
                    codex_text('assistant', 'Earlier reply'),
                    codex_event('task_started', 'auto'), codex_event('task_complete', 'auto', duration_ms=19))
        self.assert_worked(codex, {})

        for prior_duration, expected in ((None, {}), (42, {'Earlier reply': 42})):
            with self.subTest(prior_duration=prior_duration):
                claude = self.entry('claude', str(prior_duration))
                self.append(claude, claude_msg('user', 'First task'), claude_msg('assistant', 'Earlier reply'),
                            claude_end(prior_duration), claude_attachment('queued_command', prompt=TASK_NOTICE),
                            claude_end(293804))
                self.assert_worked(claude, expected)

    def test_claude_task_notification_can_start_a_turn_without_a_visible_prompt(self):
        entry = self.entry('claude')
        self.append(entry, claude_msg('user', 'First task'), claude_msg('assistant', 'Earlier reply'),
                    claude_msg('user', TASK_NOTICE, turnOrigin='task_notification'), claude_end(21994))
        self.assert_worked(entry, {})
        self.append(entry, claude_msg('user', TASK_NOTICE, turnOrigin='task_notification'),
                    claude_msg('assistant', 'Background result', stop_reason='end_turn'), claude_end(293804))
        self.assert_worked(entry, {'Background result': 293804})

    def test_aborted_codex_turn_leaves_its_reply_unmarked_before_a_new_turn(self):
        entry = self.entry('codex')
        self.append(entry, codex_event('task_started'), codex_text('user', 'First task'),
                    codex_text('assistant', 'Partial reply'), codex_event('turn_aborted', reason='interrupted'),
                    codex_event('task_started', 'next'), CODEX_TOOL,
                    codex_text('assistant', 'Next reply'), codex_event('task_complete', 'next', duration_ms=42))
        self.assert_worked(entry, {'Next reply': 42})

    def test_sub_agent_user_turn_with_another_root_turn_is_marked(self):
        # Codex 0.172 sub-agent rollout: a message from the root agent starts a "user" turn whose root_turn_id is the
        # root agent's turn, not its own. It is still this thread's turn (live rollout, 2026-11-30).
        entry = self.entry('codex')
        self.append(entry, codex_event('task_started', 'child', root_turn_id='parent'), codex_text('user', 'Check the logs'),
                    CODEX_TOOL)
        self.assertTrue(server.snapshot(entry)['busy'])
        self.append(entry, codex_text('assistant', 'Logs are clean'),
                    codex_event('task_complete', 'child', stamp=END, root_turn_id='parent', duration_ms=4169))
        self.assert_worked(entry, {'Logs are clean': 4169})
        self.assertFalse(server.snapshot(entry)['busy'])

    def test_end_record_of_another_turn_marks_nothing(self):
        entry = self.entry('codex')
        self.append(entry, codex_event('task_started'), codex_text('user', 'Run the check'),
                    codex_text('assistant', 'Final result'),
                    codex_event('task_complete', 'other', stamp=END, duration_ms=4169))
        self.assert_worked(entry, {})
        self.append(entry, codex_event('task_complete', stamp=END))  # no duration_ms: the span from task_started
        self.assert_worked(entry, {'Final result': 1555})

    def test_claude_stop_hook_and_sidechain_do_not_complete_the_main_turn(self):
        entry = self.entry('claude')
        self.append(entry, claude_msg('user', 'Run the check'),
                    claude_msg('assistant', 'First reply', stop_reason='end_turn'),
                    claude_end(1, sidechain=True),
                    claude_attachment('hook_blocking_error', hookName='Stop', blockingError='Repeat the check'))
        self.assert_worked(entry, {})
        self.append(entry, CLAUDE_TOOL, CLAUDE_RESULT,
                    claude_msg('assistant', 'Final reply', stop_reason='end_turn'), claude_end(3555713))
        self.assert_worked(entry, {'Final reply': 3555713})

    def test_closing_after_a_tool_leaves_an_earlier_reply_without_a_duration(self):
        entry = self.entry('codex')
        self.append(entry, codex_event('task_started'), codex_text('user', 'Run the check'),
                    codex_text('assistant', 'Starting', phase='commentary'), CODEX_TOOL,
                    codex_event('task_complete', duration_ms=42))
        self.assert_worked(entry, {})

    def test_codex_fallback_requires_matching_turn_and_usable_record_timestamps(self):
        cases = (
            ('missing', 'root', START, END, {}, 1555),
            ('negative', 'root', START, END, {'duration_ms': -1}, 1555),
            ('bool', 'root', START, END, {'duration_ms': True}, 1555),
            ('zero', 'root', START, END, {'duration_ms': 0}, 0),
            ('mismatch', 'other', START, END, {}, None),
            ('no-id', None, START, END, {}, None),
            ('bad-stamp', 'root', START, 'unknown', {}, None),
            ('reversed', 'root', END, START, {}, None),
        )
        for name, turn_id, started, ended, fields, expected in cases:
            with self.subTest(name=name):
                entry = self.entry('codex', name)
                self.append(entry, codex_event('task_started', None if name == 'no-id' else 'root', stamp=started),
                            codex_text('assistant', 'Result'), codex_event('task_complete', turn_id, stamp=ended, **fields))
                self.assert_worked(entry, {} if expected is None else {'Result': expected})

    def test_snapshot_updates_the_same_reply_after_the_end_record_is_appended(self):
        cases = (
            ('codex', [codex_event('task_started'), codex_text('user', 'Run the check'),
                       CODEX_TOOL, codex_text('assistant', 'Result')],
             codex_event('task_complete', stamp=END, duration_ms=876), 876),
            ('claude', [claude_msg('user', 'Run the check'), CLAUDE_TOOL, CLAUDE_RESULT,
                        claude_msg('assistant', 'Result', stop_reason='end_turn')], claude_end(4321), 4321),
        )
        for agent, records, end, duration in cases:
            with self.subTest(agent=agent):
                entry = self.entry(agent)
                self.append(entry, *records)
                notice = dict(id='terminal:notice', role='assistant', kind='notice', text='Terminal notice', time=END)
                with patch.object(server.terminal_replies, 'saved', return_value=[notice]):
                    before = server.snapshot(entry)['messages']
                    self.assertEqual([row.get('kind') for row in before], [None, 'actions', None, 'notice'])
                    self.assertNotIn('worked_ms', before[-2])
                    self.append(entry, end)
                    after = server.snapshot(entry)['messages']
                self.assertEqual(after, before[:2] + [dict(before[-2], worked_ms=duration), notice])

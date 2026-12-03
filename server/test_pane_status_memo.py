"""The last frame is reusable while age, files and extra captures still change."""
import unittest_isolated  # noqa: F401

from collections import OrderedDict
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import choice_state
import claude_dialog
import terminal_input as terminal

FIXTURES = Path(__file__).with_name('fixtures')


class PaneStatusMemoTests(unittest.TestCase):
    def setUp(self):
        self.entry = {'id': '%42', 'agent': 'claude', 'owner_pid': 1, 'process_start': 1, 'writable': True}
        self.screen = '❯ \n'
        self.now = 1_800_000_001
        self.run = Mock(side_effect=self.capture)
        self.enterContext(patch.object(terminal, '_STATUS_SCREENS', OrderedDict()))
        self.enterContext(patch.object(terminal, '_attention_seen', {}))
        self.enterContext(patch.object(terminal, '_login_progress', {}))
        self.enterContext(patch.object(terminal, 'time', SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now)))

    def capture(self, command, **_):
        self.assertEqual(command[1], 'capture-pane')
        self.assertNotIn('-S', command)
        return SimpleNamespace(stdout=self.screen)

    def status(self, **entry):
        return terminal.live_status(dict(self.entry, **entry), self.run)

    def test_equal_frame_reuses_parse_but_keeps_captures_and_replaces_old_frame(self):
        with patch.object(terminal, 'approval', wraps=terminal.approval) as parse:
            self.assertEqual(self.status(), self.status())
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(self.run.call_count, 4)  # visible + suggestion both times

            self.screen = '\x1b[1m❯ \x1b[0m\n'  # same plain text, different styled capture
            self.status()
            self.status()
            self.assertEqual(parse.call_count, 2)

            self.screen = '❯ \n'
            self.status()
            self.assertEqual(parse.call_count, 3)
            self.status(process_start=2)
            self.assertEqual(parse.call_count, 4)

    def test_history_change_reparses_even_with_the_same_visible_frame(self):
        whole = (FIXTURES / 'claude_dialog_resume_tall.ansi').read_text()
        self.screen = '\n'.join(whole.splitlines()[-20:])
        history = whole

        def capture(command, **_):
            self.assertEqual(command[1], 'capture-pane')
            return SimpleNamespace(stdout=history if '-S' in command else self.screen)

        self.run.side_effect = capture
        with patch.object(claude_dialog, 'parse', wraps=claude_dialog.parse) as parse:
            first = self.status()
            self.assertEqual(first['attention']['dialog']['title'], 'Resume session')
            self.assertEqual(first, self.status())
            parse.assert_called_once()
            history = whole.replace('Resume session', 'Resume chats')
            self.assertEqual(self.status()['attention']['dialog']['title'], 'Resume chats')
            self.assertEqual(parse.call_count, 2)
        self.assertEqual(sum('-S' in call.args[0] for call in self.run.call_args_list), 3)

    def test_registry_and_cron_clock_stay_live_while_frame_is_unchanged(self):
        thread = '12345678-1234-1234-1234-123456789abc'
        cache = Path(self.enterContext(TemporaryDirectory()))
        hooks = cache / 'hooks'
        hooks.mkdir()
        (hooks / f'{thread}.json').write_text(json.dumps({
            'session_id': thread, 'session_crons': [{'id': 'job', 'schedule': '* * * * *'}],
        }))
        registry = cache / 'registry.json'
        registry.write_text(json.dumps({'status': 'waiting', 'waitingFor': 'permission prompt',
                                        'statusUpdatedAt': self.now * 1000}))
        with patch.object(terminal.paths, 'CACHE', cache), \
                patch.object(terminal.claude_hooks, 'time', terminal.time), \
                patch.object(terminal, 'approval', wraps=terminal.approval) as parse:
            kwargs = {'thread': thread, 'registry': registry}
            early = self.status(**kwargs)
            self.assertEqual(early['state'], 'Idle')
            self.now += 60
            late = self.status(**kwargs)
            self.assertEqual(late['state'], 'Approval')
            self.assertEqual(late['crons'][0]['next'], early['crons'][0]['next'] + 60)
            registry.write_text('{"status":"busy"}')
            self.assertEqual(self.status(**kwargs)['state'], 'Working')
            parse.assert_called_once()

    def test_changed_codex_rollout_rechecks_the_hook_on_the_same_frame(self):
        thread = '12345678-1234-1234-1234-123456789abc'
        cache = Path(self.enterContext(TemporaryDirectory()))
        hooks = cache / 'hooks'
        hooks.mkdir()
        (hooks / f'{thread}.json').write_text(json.dumps({
            'session_id': thread, 'agent': 'codex', 'busy': True, 'reported_at': self.now - 10,
        }))
        rollout = cache / 'rollout.jsonl'

        def write_record(at):
            rollout.write_text(json.dumps({
                'type': 'event_msg', 'payload': {'type': 'task_complete'},
                'timestamp': datetime.fromtimestamp(at, timezone.utc).isoformat(),
            }) + '\n')

        self.screen = '› \n'
        kwargs = {'agent': 'codex', 'thread': thread, 'transcript': str(rollout)}
        write_record(self.now - 20)
        with patch.object(terminal.paths, 'CACHE', cache), \
                patch.object(terminal.claude_hooks, 'time', terminal.time), \
                patch.object(terminal.claude_hooks, '_newer_codex_event',
                             wraps=terminal.claude_hooks._newer_codex_event) as parse:
            self.assertEqual(self.status(**kwargs)['state'], 'Working')
            self.assertEqual(self.status(**kwargs)['state'], 'Working')
            parse.assert_called_once()
            write_record(self.now - 5)
            self.assertEqual(self.status(**kwargs)['state'], 'Idle')
            self.assertEqual(parse.call_count, 2)

    def test_mutating_a_returned_dialog_does_not_change_the_next_status(self):
        self.screen = (FIXTURES / 'claude_dialog_mcp.ansi').read_text()
        first = self.status()
        first['attention']['dialog']['blocks'].clear()
        self.assertTrue(self.status()['attention']['dialog']['blocks'])

    def test_memo_evicts_the_least_recent_pane(self):
        with patch.object(terminal, '_STATUS_SCREEN_LIMIT', 2):
            self.status(id='%1')
            self.status(id='%2')
            self.status(id='%1')
            self.status(id='%3')
        self.assertEqual(list(terminal._STATUS_SCREENS), ['%1', '%3'])

    def test_style_snapshot_is_shared_across_rows_until_the_next_sgr(self):
        rows = choice_state._rows('\x1b[1mab\nc\x1b[22md\n')
        bold, same_run = rows[0][1]
        self.assertIs(bold, same_run)
        self.assertIs(bold, rows[1][1][0])
        self.assertTrue(bold['bold'])
        self.assertFalse(rows[1][1][1]['bold'])
        with self.assertRaises(TypeError):
            bold['bold'] = False
        self.assertEqual(choice_state._rows('valid\ninvalid\x1b[K\n'), [])
        self.assertEqual(choice_state._rows('valid\ninvalid\x00\n'), [])

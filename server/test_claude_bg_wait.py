"""B1368: a Claude turn that ended while a background agent runs shows Idle, and its state stays Working.

Claude Code 2.1.346 keeps its session registry (and `claude agents --json`) at "busy" after the turn ends while a
background agent runs. The state keeps main's rule (registry busy or a spinner on screen), so every writer, close,
sleep, restart and tidy path behaves as on main (Codex r3, fallback). Only the display flag backgroundWait changes:
the UI shows Idle with the agent chip and the end-of-turn notification fires. The flag needs the proof that the main
turn ended: Tether's last main hook event is a Stop newer than the registry stamp, a background agent Tether saw start
has not stopped, the transcript ends with the turn's turn_duration record (written after every Stop hook) with only
wait records after it, and the Stop pairs with that turn end. Anything else leaves the flag off.
"""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

import claude_hooks
import helper_close
import paths
import push
import sleep_tabs
import task_tree
import terminal_input as terminal


FIXTURES = Path(__file__).parent / 'fixtures' / 'claude_2.1.346_bg_wait'
REGISTRY = json.loads((FIXTURES / 'registry.json').read_text())
THREAD = REGISTRY['sessionId']
BUSY_AT = REGISTRY['statusUpdatedAt'] / 1000  # the registry stamp is in ms
CAPTURED = (FIXTURES / 'transcript.jsonl').read_text()
STOP_AT = json.loads((FIXTURES / 'hook.json').read_text())['stop_at']  # after the final reply, before the turn end


def iso(at):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def turn_end(at, pending=1):
    return {'parentUuid': 'p', 'isSidechain': False, 'type': 'system', 'subtype': 'turn_duration', 'durationMs': 900,
            'pendingBackgroundAgentCount': pending, 'timestamp': iso(at), 'uuid': 'u', 'isMeta': False}


def reply(at):
    return {'type': 'assistant', 'isSidechain': False, 'timestamp': iso(at), 'message': {'role': 'assistant'}}


def record(kind, at=None, **fields):
    return dict({'type': kind, 'sessionId': THREAD}, **({'timestamp': iso(at)} if at is not None else {}), **fields)


def snapshot(at):
    return {'type': 'file-history-snapshot', 'messageId': 'm', 'isSnapshotUpdate': False,
            'snapshot': {'messageId': 'm', 'trackedFileBackups': {}, 'timestamp': iso(at)}}


WAIT_TAIL = [snapshot(BUSY_AT + 1), record('data-flow-records', v=1, records=[]), record('tools-used', tools=['Agent'])]


class BackgroundWaitTests(unittest.TestCase):
    def setUp(self):
        self.cache = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CACHE', self.cache))
        self.enterContext(patch.dict('os.environ', MOBILE_TMUX_CACHE=str(self.cache)))
        self.registry = self.cache / 'registry.json'
        self.registry.write_text(json.dumps(REGISTRY))
        self.transcript = self.cache / (THREAD + '.jsonl')
        self.transcript.write_text(CAPTURED)
        self.entry = {'agent': 'claude', 'id': '%42', 'thread': THREAD, 'registry': str(self.registry),
                      'transcript': str(self.transcript)}
        self.run = Mock(side_effect=AssertionError('status must not touch tmux'))
        self.enterContext(patch.object(terminal, 'capture_quota_notices'))
        self.enterContext(patch.object(terminal, 'attention', return_value=None))
        self.enterContext(patch.object(terminal.prompt_actions, 'panel', return_value=None))
        self.enterContext(patch.object(terminal, 'suggestion', return_value=''))
        self.screen = (FIXTURES / 'bg_wait.ansi').read_text(encoding='utf-8')
        self.now = BUSY_AT + 60
        self.enterContext(patch.object(claude_hooks.time, 'time', side_effect=lambda: self.now))

    def feed(self, event, at, **extra):
        claude_hooks.capture(dict(session_id=THREAD, hook_event_name=event, **extra), at)

    def stop(self, at, **extra):
        """A turn that started a background agent and then ended."""
        self.feed('SubagentStart', at - 1, agent_id='bg', agent_type='general-purpose')
        self.feed('Stop', at, **extra)

    def write(self, *records, base=None):
        lines = [json.dumps(item) + '\n' for item in records]
        self.transcript.write_text((CAPTURED if base is None else base) + ''.join(lines))

    def append(self, *records):
        self.write(*records, base=self.transcript.read_text())

    def status(self, screen=None):
        return terminal._live_status(self.entry, self.run, self.screen if screen is None else screen)

    def state(self, screen=None):
        """The state the UI shows. The server state keeps main's Working; only the flag turns the label to Idle."""
        status = self.status(screen)
        if status.get('backgroundWait') is True:
            self.assertEqual(status['state'], 'Working')
            return 'Idle'
        return status['state']

    def busy(self):
        return claude_hooks.claude_busy(self.entry, json.loads(self.registry.read_text()))

    def test_captured_wait_is_idle(self):
        (self.cache / 'hooks').mkdir()
        shutil.copy(FIXTURES / 'hook.json', self.cache / 'hooks' / (THREAD + '.json'))
        self.assertIn('Waiting for 1 background agent to finish', terminal.prompt_actions.plain(self.screen))
        self.assertIs(terminal.claude_screen_working(terminal.prompt_actions.plain(self.screen)), False)
        self.assertEqual(self.status(), {'state': 'Working', 'approval': None, 'backgroundWait': True})
        self.assertEqual(self.state(), 'Idle')
        self.assertIs(self.busy(), False)

    def test_turn_states_in_the_wait(self):
        self.feed('UserPromptSubmit', BUSY_AT)
        self.assertEqual(self.state(), 'Working')  # the turn runs: no Stop yet
        task = {'id': 'a1', 'type': 'subagent', 'status': 'running', 'agent_type': 'general-purpose'}
        self.stop(STOP_AT, background_tasks=[task])
        self.assertEqual(self.state(), 'Idle')
        # A new prompt in the wait starts a new turn. The registry stamp does not move; the hook and transcript do.
        self.now += 100
        self.feed('UserPromptSubmit', BUSY_AT + 150)
        self.append(snapshot(BUSY_AT + 150), record('user', BUSY_AT + 150), reply(BUSY_AT + 154))
        self.assertEqual(self.state(), 'Working')
        self.assertIs(self.busy(), True)
        self.stop(BUSY_AT + 155, background_tasks=[task])
        self.assertEqual(self.state(), 'Working')  # Stop hooks still run: no turn_duration yet
        self.append(record('system', BUSY_AT + 155, subtype='stop_hook_summary', isSidechain=False), turn_end(BUSY_AT + 155.1))
        self.assertEqual(self.state(), 'Idle')

    def test_second_case_two_agents_long_wait_and_dropped_task_list(self):
        # A second input of the same kind: two agents, an empty task list, and a wait longer than TURN_MAX_AGE.
        self.feed('UserPromptSubmit', BUSY_AT)
        self.feed('SubagentStart', BUSY_AT + 1, agent_id='a1', agent_type='general-purpose')
        self.feed('SubagentStart', BUSY_AT + 2, agent_id='a2', agent_type='Explore')
        self.feed('Stop', BUSY_AT + 5, background_tasks=[])
        self.write(record('user', BUSY_AT + 1), reply(BUSY_AT + 4), turn_end(BUSY_AT + 5.2, pending=2), *WAIT_TAIL, *WAIT_TAIL,
                   base='')  # the first turn
        self.now = BUSY_AT + claude_hooks.TURN_MAX_AGE + 600
        self.assertEqual(self.state(), 'Idle')

    def test_registry_rules_without_newer_proof(self):
        cases = {
            'no hook record': [],
            'Stop older than the registry stamp': [('Stop', BUSY_AT - 1, {})],
            'Stop at the registry stamp': [('Stop', BUSY_AT, {})],
            'resume after a Stop': [('Stop', STOP_AT, {}), ('SessionStart', BUSY_AT + 6, {'source': 'resume'})],
            'compact after a Stop': [('Stop', STOP_AT, {}), ('SessionStart', BUSY_AT + 6, {'source': 'compact'})],
            'resume alone': [('SessionStart', BUSY_AT + 6, {'source': 'resume'})],
            'Stop failed': [('StopFailure', BUSY_AT + 5, {'error': 'server_error'})],
            'permission ask after a Stop': [('Stop', STOP_AT, {}), ('PermissionRequest', BUSY_AT + 6, {'tool_name': 'Bash'})],
            'tool done after a Stop': [('Stop', STOP_AT, {}),
                                       ('PostToolUse', BUSY_AT + 6, {'tool_name': 'Bash', 'tool_use_id': 't1'})],
            'session ended': [('Stop', STOP_AT, {}), ('SessionEnd', BUSY_AT + 6, {})],
            'tool started after a Stop': [('Stop', STOP_AT, {}),
                                          ('PreToolUse', BUSY_AT + 6, {'tool_name': 'Bash', 'tool_use_id': 't1'})],
            'tool running': [('PreToolUse', BUSY_AT + 5, {'tool_name': 'Bash', 'tool_use_id': 't1'})],
            'other session': [('Stop', STOP_AT, {'session_id': 'other'})],
        }
        for name, events in {'control: the Stop alone': [('Stop', STOP_AT, {})], **cases}.items():
            with self.subTest(name=name):
                shutil.rmtree(self.cache / 'hooks', ignore_errors=True)
                self.feed('SubagentStart', BUSY_AT + 0.5, agent_id='bg')  # only the case's proof is missing
                for event, at, extra in events:
                    claude_hooks.capture(dict({'session_id': THREAD, 'hook_event_name': event}, **extra), at)
                expected = 'Idle' if name.startswith('control') else 'Working'
                self.assertEqual(self.state(), expected)
                self.assertIs(self.busy(), expected == 'Working')
        # A turn that paired but ended before the registry turned busy again: a newer turn runs.
        shutil.rmtree(self.cache / 'hooks')
        self.write(record('user', BUSY_AT - 9), reply(BUSY_AT - 3), turn_end(BUSY_AT - 0.5), base='')
        self.stop(BUSY_AT - 1)
        self.assertEqual(self.state(), 'Working')
        self.registry.write_text(json.dumps(dict(REGISTRY, statusUpdatedAt=(BUSY_AT - 10) * 1000)))
        self.assertEqual(self.state(), 'Idle')  # the control: the same turn under an older registry stamp

    def test_registry_from_another_session_or_without_stamp_is_not_overridden(self):
        self.stop(STOP_AT)
        for registry in (dict(REGISTRY, sessionId='other'), {k: v for k, v in REGISTRY.items() if k != 'statusUpdatedAt'},
                         dict(REGISTRY, statusUpdatedAt='soon')):
            with self.subTest(registry=registry):
                self.registry.write_text(json.dumps(registry))
                self.assertEqual(self.state(), 'Working')

    def test_registry_idle_and_screen_spinner_keep_their_meaning(self):
        self.feed('Stop', STOP_AT)
        self.registry.write_text(json.dumps(dict(REGISTRY, status='idle')))
        self.assertIs(self.busy(), False)
        self.registry.write_text(json.dumps(REGISTRY))
        working = (Path(__file__).parent / 'fixtures' / 'claude_2.1.331_working' / 'working.ansi').read_text(encoding='utf-8')
        self.assertEqual(self.status(working), {'state': 'Working', 'approval': None})  # a spinner: no flag

    def test_side_question_overlay_keeps_mains_rule(self):
        """/btw keeps main's state (the registry when it has a status). Codex r3 #5b: while the side answer streams,
        the flag stays off, so a busy registry never shows Idle under an answering overlay."""
        import side_question
        side = {'reason': 'side', 'answering': False}
        with patch.object(side_question, 'observe', return_value=side):
            self.assertEqual(self.status(''), {'state': 'Working', 'approval': None, 'attention': side})
            self.stop(STOP_AT)
            self.assertEqual(self.status(''), {'state': 'Working', 'approval': None, 'attention': side,
                                               'backgroundWait': True})
            side['answering'] = True
            self.assertEqual(self.status(''), {'state': 'Working', 'approval': None, 'attention': side})
            side['answering'] = False
            self.append(record('user', BUSY_AT + 20))  # a new turn behind the overlay
            self.assertEqual(self.state(''), 'Working')

    def test_side_question_keeps_its_rule_without_a_busy_registry(self):
        import side_question
        side = {'reason': 'side', 'answering': True}
        with patch.object(side_question, 'observe', return_value=side):
            self.registry.write_text(json.dumps(dict(REGISTRY, status='idle')))
            self.append(record('user', BUSY_AT + 20))  # the agent ended and handed its result back
            self.assertEqual(self.status(''), {'state': 'Idle', 'approval': None, 'attention': side})
            self.registry.write_text(json.dumps({k: v for k, v in REGISTRY.items() if k != 'status'}))
            self.assertEqual(self.state(''), 'Working')

    def test_finished_notification_fires_at_turn_end(self):
        send = Mock()
        notifier = push.Notifier(send, settle=0, minimum_work=0, clock=lambda: 100)
        self.feed('UserPromptSubmit', BUSY_AT)
        notifier.observe(self.entry, self.status())
        send.assert_not_called()
        self.stop(STOP_AT)
        status = self.status()
        notifier.observe(self.entry, status)
        payload, urgent = send.call_args.args
        self.assertEqual(payload['body'], push.Notifier.MESSAGES['done'])
        self.assertEqual(status['state'], 'Working')  # the notifier reads a copy; other readers keep Working
        # The agent ends and hands back a turn: Working again, and a second done fires only after that turn.
        send.reset_mock()
        self.feed('SubagentStop', BUSY_AT + 70, agent_id='bg')
        notifier.observe(self.entry, self.status())
        send.assert_not_called()

    def test_flag_reaches_the_tab_list_and_the_notifier(self):
        """The real server path: pane capture -> cached status -> session list row and the push monitor."""
        import server
        self.feed('UserPromptSubmit', BUSY_AT)
        self.stop(STOP_AT)
        entry = dict(self.entry, owner_pid=1, writable=True, tmux_session='s', label='l')
        self.enterContext(patch.object(terminal, 'capture', return_value=self.screen))
        self.enterContext(patch.object(terminal, 'login_capture', side_effect=lambda entry, screen, *_, **__: screen))
        self.enterContext(patch.dict(server.STATUS_CACHE, clear=True))
        self.assertEqual({key: server.session_row(entry).get(key) for key in ('state', 'backgroundWait')},
                         {'state': 'Working', 'backgroundWait': True})
        seen = []
        self.enterContext(patch.object(server, 'NOTIFIER', Mock(observe=lambda _entry, status, **_: seen.append(status))))
        self.enterContext(patch.object(server.helper_tabs, 'read_panes', return_value={}))
        server._observe_push([entry])
        self.assertEqual((seen[0]['state'], seen[0]['backgroundWait']), ('Working', True))

    def test_stopped_overlay_is_not_read_as_a_finished_turn(self):
        send = Mock()
        notifier = push.Notifier(send, settle=0, minimum_work=0, clock=lambda: 100)
        notifier.observe(self.entry, {'state': 'Working', 'approval': None})
        notifier.observe(self.entry, {'state': 'Stopped', 'approval': None, 'backgroundWait': True})
        self.assertEqual(notifier.seen[self.entry['id']]['state'], 'Stopped')

    def test_sleep_still_refuses_while_the_background_agent_runs(self):
        # Sleep ends the Claude process, and with it the background agent.
        self.feed('Stop', STOP_AT)
        entry = dict(self.entry, owner_pid=REGISTRY['pid'], process_start=7)
        with patch.object(sleep_tabs.procinfo, 'comm', return_value='claude'), \
                patch.object(sleep_tabs.procinfo, 'start_ticks', return_value=7):
            with self.assertRaises(sleep_tabs.Refused) as refused:
                sleep_tabs._bounded_binding(entry, lambda: None)
        self.assertEqual(str(refused.exception), sleep_tabs._reason('busy'))


    def test_transcript_must_end_with_the_turn_end(self):
        """Codex r1 #1 and #2: Idle needs the turn's end in the transcript, with only wait records after it."""
        end = turn_end(BUSY_AT + 5.5)  # the Stop (STOP_AT) lies between the reply and this turn end
        cases = {
            'Stop hooks still run': [record('system', BUSY_AT + 5.4, subtype='stop_hook_summary', isSidechain=False)],
            'prompt queued': [end, record('queue-operation', BUSY_AT + 9, operation='enqueue')],
            'prompt sent': [end, record('user', BUSY_AT + 9)],
            'agent result': [end, record('attachment', BUSY_AT + 9)],
            'newer file snapshot': [end, snapshot(BUSY_AT + 9)],
            'unknown record': [end, record('new-kind')],
            'local command': [end, record('system', BUSY_AT + 9, subtype='local_command')],
            'no background agent left': [turn_end(BUSY_AT + 5.5, pending=0)],
            'old version without the count': [{k: v for k, v in end.items() if k != 'pendingBackgroundAgentCount'}],
            'subagent turn end': [dict(end, isSidechain=True)],
            'turn end in the future': [turn_end(self.now + 5)],
        }
        self.stop(STOP_AT)
        for name, records in {'control: the turn end alone': [end], **cases}.items():
            with self.subTest(name=name):
                self.write(record('user', BUSY_AT + 1), reply(BUSY_AT + 5.2), *records, base='')
                self.assertEqual(self.state(), 'Idle' if name.startswith('control') else 'Working')
        for name, tail in {'cut line': '{"type":"user"', 'not JSON': 'oops\n', 'empty': ''}.items():
            with self.subTest(name=name):
                self.transcript.write_text(('' if name == 'empty' else CAPTURED) + tail)
                self.assertEqual(self.state(), 'Working')
        self.transcript.unlink()
        self.assertEqual(self.state(), 'Working')
        self.assertIs(claude_hooks.claude_busy({k: v for k, v in self.entry.items() if k != 'transcript'}, REGISTRY), True)
        self.write(*WAIT_TAIL)  # the wait records that 2.1.346 writes keep Idle
        self.assertEqual(self.state(), 'Idle')

    def test_prompt_whose_capture_lost_the_lock_keeps_working(self):
        """Codex r1 #2: the capture drops an event when the writer lock times out; the prompt mark stays."""
        import file_lock
        self.stop(STOP_AT)
        self.assertEqual(self.state(), 'Idle')
        ticks = iter(range(100))
        with patch.object(file_lock, 'exclusive', side_effect=BlockingIOError), \
                patch.object(claude_hooks.time, 'monotonic', side_effect=lambda: next(ticks)):
            self.feed('UserPromptSubmit', BUSY_AT + 30)
        self.assertEqual(json.loads((self.cache / 'hooks' / (THREAD + '.json')).read_text())['stop_at'], STOP_AT)
        self.assertEqual(self.state(), 'Working')  # the transcript has no user record yet either
        self.feed('Stop', BUSY_AT + 40)
        self.append(record('user', BUSY_AT + 30), reply(BUSY_AT + 39), turn_end(BUSY_AT + 40.1))
        self.assertEqual(self.state(), 'Idle')  # a later Stop and turn end prove that turn ended too
        self.feed('UserPromptSubmit', BUSY_AT + 40, agent_id='a1')  # a subagent prompt leaves no mark
        self.assertEqual(self.state(), 'Idle')

    def test_background_agent_end_clears_the_proof(self):
        """Codex r3 #5a: the first of two agents ends and hands a turn back with no UserPromptSubmit."""
        self.feed('UserPromptSubmit', BUSY_AT)
        self.feed('SubagentStart', BUSY_AT + 1, agent_id='a1', agent_type='general-purpose')
        self.feed('SubagentStart', BUSY_AT + 2, agent_id='a2', agent_type='Explore')
        self.feed('Stop', STOP_AT)
        self.assertEqual(self.state(''), 'Idle')
        self.feed('SubagentStop', BUSY_AT + 50, agent_id='a1')
        self.assertEqual(self.status(''), {'state': 'Working', 'approval': None})
        self.assertIs(self.busy(), True)
        self.stop(BUSY_AT + 55)  # a SubagentStart and Stop with no turn end after them: still no proof
        self.assertEqual(self.state(''), 'Working')

    def test_claude_helper_subagent_stop_keeps_the_proof(self):
        """Live 2.1.346 event log: after a main Stop, Claude sends SubagentStop for its own helper (an id with no
        SubagentStart and no agent_type). The tracked background agent still runs, so the wait still shows Idle."""
        self.feed('UserPromptSubmit', BUSY_AT)
        self.stop(STOP_AT)
        self.feed('SubagentStop', STOP_AT + 1.8, agent_id='a033d697bfbfeb004')
        self.assertEqual(self.state(''), 'Idle')
        self.feed('SubagentStop', STOP_AT + 58, agent_id='bg', agent_type='general-purpose')  # the real handback
        self.assertEqual(self.state(''), 'Working')

    def test_close_paths_keep_mains_working(self):
        """Codex r3 fallback: every writer, close, sleep, restart and tidy path reads main's Working in the wait."""
        import tab_tidy
        self.stop(STOP_AT)
        status = self.status()
        self.assertIs(status.get('backgroundWait'), True)
        self.assertEqual(status['state'], 'Working')
        self.assertEqual(task_tree.state(status), 'working')
        self.assertEqual(helper_close.close_bucket(status), 'working')
        self.assertIs(helper_close.quiet(self.entry, lambda entry: status, self.run), False)
        self.assertIn('busy', list(sleep_tabs._status_blockers(status)))
        self.assertNotIn(status['state'], helper_close.QUIET)  # self_close.watch waits on this set
        with self.assertRaises(RuntimeError):
            tab_tidy.close_case(dict(self.entry, pane_name='Worker'), status, '', None, Mock(), server=None,
                                role='owner', timeline=None, last_turn=None, user_prompt_at=None,
                                watching=lambda pane: False, version=None)

    def test_state_equals_mains_rule(self):
        """The parity table: the state is Working when the registry says busy or a spinner shows, as on main, with
        or without the hook proof. The proof only adds the display flag."""
        working = (Path(__file__).parent / 'fixtures' / 'claude_2.1.331_working' / 'working.ansi').read_text(encoding='utf-8')
        registries = {'busy': REGISTRY, 'idle': dict(REGISTRY, status='idle'),
                      'no status': {k: v for k, v in REGISTRY.items() if k != 'status'}, 'missing': None}
        for proof in (False, True):
            shutil.rmtree(self.cache / 'hooks', ignore_errors=True)
            if proof:
                self.stop(STOP_AT)
            for name, registry in registries.items():
                for screen_name, screen in (('none', ''), ('wait', None), ('spinner', working)):
                    with self.subTest(proof=proof, registry=name, screen=screen_name):
                        if registry is None:
                            self.registry.unlink(missing_ok=True)
                        else:
                            self.registry.write_text(json.dumps(registry))
                        status = self.status(screen)
                        main = 'Working' if screen_name == 'spinner' or name == 'busy' else 'Idle'
                        self.assertEqual(status['state'], main)
                        flagged = proof and name == 'busy' and screen_name != 'spinner'
                        self.assertIs(status.get('backgroundWait', False), flagged)

    def test_idle_reminder_keeps_the_proof_and_other_events_clear_it(self):
        self.stop(STOP_AT)
        self.feed('Notification', BUSY_AT + 65, notification_type='idle_prompt')
        self.assertEqual(self.state(), 'Idle')
        self.feed('Notification', BUSY_AT + 67, notification_type='permission_prompt')
        self.assertEqual(self.state(), 'Working')

    def test_hook_state_must_be_quiet(self):
        """A second guard: every other main event clears stop_at, but a state that still says busy, waiting, a tool
        running or a session ended never proves the turn ended."""
        self.stop(STOP_AT)
        path = self.cache / 'hooks' / (THREAD + '.json')
        good = json.loads(path.read_text())
        self.assertEqual(self.state(), 'Idle')
        for name, change in {'busy': {'busy': True}, 'waiting': {'waiting': True}, 'tool running': {'tools': {'t1': 1}},
                             'session ended': {'ended': True}, 'no busy field': {'busy': None}}.items():
            with self.subTest(name=name):
                path.write_text(json.dumps(dict(good, **change)))
                self.assertEqual(self.state(), 'Working')
                self.assertIs(self.busy(), True)

    def test_stop_pairs_with_its_own_turn_end(self):
        """Codex r2 #1: a Stop counts only with the turn_duration of the same turn."""
        self.stop(STOP_AT)
        # A later turn ended (its turn_duration is here), but its Stop was lost: the old Stop belongs to the old turn.
        self.append(record('user', BUSY_AT + 20), reply(BUSY_AT + 29), turn_end(BUSY_AT + 30))
        self.assertEqual(self.state(), 'Working')
        self.assertIs(self.busy(), True)
        self.stop(BUSY_AT + 28)  # a Stop that a hook blocked: Claude replied again after it
        self.assertEqual(self.state(), 'Working')
        self.stop(BUSY_AT + 29.9)  # that turn's own Stop, after its final reply
        self.assertEqual(self.state(), 'Idle')
        # A turn end with no reply after the newest user record: Tether cannot pair the Stop.
        self.write(record('user', BUSY_AT + 20), reply(BUSY_AT + 25), record('user', BUSY_AT + 26),
                   turn_end(BUSY_AT + 30), base='')
        self.assertEqual(self.state(), 'Working')
        self.write(reply(BUSY_AT + 25), turn_end(BUSY_AT + 26), turn_end(BUSY_AT + 30), base='')
        self.assertEqual(self.state(), 'Working')  # an earlier turn end comes first
        # A Stop newer than the turn end belongs to a turn that has not ended yet.
        self.stop(BUSY_AT + 40)
        self.assertEqual(self.state(), 'Working')

    def test_long_transcript_pairs_inside_the_tail(self):
        """Live 2.1.346: the first turn's transcript was 622 KB of attachments, so no earlier turn end lay in the tail.
        The reply anchor sits next to the turn end, so the wait still reads Idle."""
        big = record('attachment', BUSY_AT + 10, attachment={'content': 'x' * (claude_hooks.TAIL_BYTES + 10)})
        self.write(record('user', BUSY_AT + 1), big, reply(BUSY_AT + 28), turn_end(BUSY_AT + 30), *WAIT_TAIL, base='')
        self.stop(BUSY_AT + 29)
        self.assertEqual(self.state(), 'Idle')
        # The reply itself lies outside the tail: unknown, so Working.
        big_reply = dict(reply(BUSY_AT + 28), message={'content': 'x' * (claude_hooks.TAIL_BYTES + 10)})
        self.write(record('user', BUSY_AT + 1), big_reply, turn_end(BUSY_AT + 30), *WAIT_TAIL, base='')
        self.assertEqual(self.state(), 'Working')


if __name__ == '__main__':
    unittest.main()

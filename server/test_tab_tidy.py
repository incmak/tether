"""Fixture and mock coverage for tab tidy. No real tmux commands or agent processes."""
import unittest_isolated  # noqa: F401
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, redirect_stderr
import io
import json
from pathlib import Path
import subprocess
import tempfile
from threading import Lock
import unittest
from unittest.mock import Mock, patch

import audit
import auto_resume
import helper_tabs
import injected_prompts
from own_time import own_time
import pane_transition
import prefs_sync
import prompt_actions
import server
import tab_tidy
import terminal_input
import undo

CALLER_THREAD = '0f8fad5b-d9cb-469f-a165-70867728950e'
TARGET_THREAD = '3c4a9a50-2c1e-4c5f-9b67-8d1f0e2a7b11'
FIXTURES = Path(__file__).parent / 'fixtures'
CENTERS_WITH_BACK = ('all_120.ansi', 'narrow_44.ansi', 'narrow_60.ansi', 'all_80.ansi', 'help_120.ansi')


def read(folder, name):
    return (FIXTURES / folder / name).read_text()


def trust():
    return read('claude_2.1.337_trust', 'trust_80.ansi')


def select_no(frame, glyph):
    return frame.replace('> Yes, I trust', '  Yes, I trust').replace('  No, exit', f'{glyph} No, exit')


def agy_trust():
    # The close reads agy with wrapped rows joined (tmux -J), which keeps the spaces after "No, exit".
    return read('antigravity_1.6.4_trust', 'trust_120_joined.ansi')


def center(name='no_thread_120.ansi'):
    return read('codex_0.172.0_command_center', name)


def signin(name='calling-bullet.ansi'):
    return read('codex_0.172.0_app_signin', name)


def nudge(name='nudge_120.ansi'):
    return read('codex_0.172.0_rate_nudge', name)


class StuckScreenTests(unittest.TestCase):
    def test_known_screens(self):
        fixtures = (
            ('claude', 'claude-trust', 'claude_2.1.330_trust', ('narrow_50.txt', 'home_folder.txt')),
            ('claude', 'claude-trust', 'claude_2.1.337_trust',
             ('trust_50.txt', 'trust_50.ansi', 'trust_80.txt', 'trust_80.ansi',
              'tether_tab_120.txt', 'tether_tab_120.ansi')),
            ('antigravity', 'agy-trust', 'antigravity_1.6.7_narrow',
             ('trust_120.ansi', 'trust_50.ansi', 'trust_36.ansi', 'trust_120_joined.ansi')),
            ('antigravity', 'agy-trust', 'antigravity_1.6.4_trust',
             tuple(f'trust_{width}{kind}' for width in (120, 50, 36) for kind in ('.txt', '.ansi', '_joined.ansi'))),
            ('antigravity', 'agy-trust', 'antigravity_1.6.3_trust',
             tuple(f'trust_{width}{kind}' for width in (120, 50, 36) for kind in ('.txt', '.ansi', '_joined.ansi'))),
            ('antigravity', 'agy-trust', 'antigravity_1.6.2_trust',
             tuple(f'trust_{width}{kind}' for width in (120, 50, 36) for kind in ('.txt', '.ansi', '_joined.ansi'))),
            ('antigravity', 'agy-trust', 'antigravity_1.6.1_trust',
             tuple(f'trust_{width}{kind}' for width in (120, 50, 36) for kind in ('.txt', '.ansi', '_joined.ansi'))),
            ('antigravity', 'agy-trust', 'antigravity_1.5.25_trust', ('trust_120.ansi', 'trust_50.ansi', 'trust_36.ansi')),
            ('claude', 'claude-trust', 'claude_2.1.353_screens',
             ('trust_47.ansi', 'trust_120.txt', 'trust_folder_47.txt', 'trust_home_120.ansi',
              'trust_repository_120.ansi')),
            ('codex', 'codex-command-center', 'codex_0.172.0_command_center',
             ('no_thread_120.ansi', 'reference_no_thread_120.ansi')),
            ('codex', 'codex-app-signin', 'codex_0.172.0_app_signin', ('calling-bullet.ansi', 'calling-circle.ansi')),
            ('codex', 'codex-rate-nudge', 'codex_0.172.0_rate_nudge', ('nudge_120.ansi', 'nudge_59.ansi', 'nudge_47.ansi')),
        )
        for agent, kind, folder, names in fixtures:
            for name in names:
                with self.subTest(name=name):
                    frame = read(folder, name)
                    self.assertEqual(tab_tidy.stuck_screen({'agent': agent, 'agent_version': '9.9.9'}, frame),
                                     {'kind': kind, 'digest': helper_tabs.digest(prompt_actions.plain(frame))})

    def test_command_center_with_back_is_never_first_run(self):
        for name in CENTERS_WITH_BACK:
            with self.subTest(name=name):
                self.assertIsNone(tab_tidy.stuck_screen({'agent': 'codex'}, center(name)))

    def test_rejects_nonmatching_screens(self):
        normal_approval = ('──────────────────────────────────────\n Bash command\n\n ls -la\n\n'
                           ' Do you want to proceed?\n ❯ 1. Yes\n   2. No\n\n Esc to cancel\n')
        center_quote = '• ' + center().splitlines()[0] + '\n\n› Continue\n'
        plain_trust = prompt_actions.plain(trust())
        agy = prompt_actions.plain(read('antigravity_1.6.4_trust', 'trust_120.ansi'))
        self.assertTrue(terminal_input.approval(normal_approval, claude=True)['actionable'])
        for agent, frame in [
                ('claude', normal_approval),
                ('claude', plain_trust.replace('No, exit', 'No, keep going')),
                ('claude', plain_trust.replace('Yes, I trust this folder', 'Yes, I trust this folder forever')),
                ('claude', plain_trust.replace('Enter to confirm', 'Enter to continue')),
                # A quoted card in a chat has the input box below it.
                ('claude', '● The prompt says\n' + plain_trust + '\n' + '─' * 40 + '\n❯ \n' + '─' * 40 + '\n'),
                ('claude', plain_trust.replace('Accessing workspace:', 'Workspace:')),
                ('claude', read('claude_2.1.353_screens', 'trust_repository_120.txt').replace(
                    'Yes, I trust this repository', 'Yes, I trust this folder')),
                ('claude', ''),
                ('codex', center_quote),
                ('codex', read('codex_0.172.0_command_center', 'thread_locked_120.ansi')),
                ('codex', signin().replace('2. Back', '2. Continue')),
                ('codex', signin().replace('2. Back', '2. [ ] Back')),
                # A real 59-column frame: the URL wraps onto two rows. Tether refuses it (live-checked 2026-12-06).
                ('codex', signin('narrow_59.ansi')),
                ('codex', ''),
                ('antigravity', trust()),
                ('claude', agy),
                ('antigravity', ''),
                ('antigravity', read('antigravity_1.5.25_trust', 'after_yes_120.txt')),
                ('antigravity', agy.replace('No, exit', 'No, keep going')),
                ('antigravity', agy.replace('  No, exit\n', '  No, exit\n  Yes, always\n')),
                ('antigravity', agy.replace('Yes, I trust this folder', 'Yes, I trust this folder forever')),
                ('antigravity', agy.replace('enter Confirm', 'enter Select')),
                # A selector this code does not know refuses; it does not raise.
                ('antigravity', select_no(agy, '❯')),
                ('antigravity', select_no(agy, '›')),
                ('antigravity', select_no(agy, '>>>')),
                ('antigravity', agy.replace('Accessing workspace:', 'Workspace:')),
                ('antigravity', agy.replace('contents of this project', 'plugins of this project')),
                # A quoted card in a chat has other rows above it and the input box below it.
                ('antigravity', '  The prompt says\n' + agy),
                ('antigravity', agy + '─' * 40 + '\n> \n' + '─' * 40 + '\n? for shortcuts\n')]:
            with self.subTest(agent=agent, frame=frame[:30]):
                self.assertIsNone(tab_tidy.stuck_screen({'agent': agent}, frame))


class TidyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(tab_tidy, '_recent_closes', {}))
        self.caller = dict(id='%1', agent='codex', tmux_session='$1', codex_binding='open',
                           thread=CALLER_THREAD, pane_name='Coordinator', coordinator='all')
        self.target = dict(id='%2', agent='claude', tmux_session='$1', pane_pid=22, owner_pid=24,
                           registry='/fixture/registry.json', thread=TARGET_THREAD, pane_name='Worker',
                           agent_version='2.1.337', writable=True)
        self.record = dict(owner_pane='%1', owner_thread=CALLER_THREAD, helper_thread=TARGET_THREAD, sent_at=1)
        self.entries = [self.caller, self.target]
        self.lock = Lock()
        self.events = []
        self.fresh = Mock(return_value=self.entries)
        self.status = Mock(return_value={'state': 'Idle'})
        self.capture = Mock(return_value='ready')
        self.web_draft = Mock(return_value='')
        self.timeline = Mock(return_value={'finished': 10})
        self.user_prompt_at = Mock(return_value=0)
        self.last_turn = Mock(return_value={'text': 'Work finished.\nNeeds you: no'})
        self.watching = Mock(return_value=False)
        self.real_draft = terminal_input._captured_draft
        self.draft = self.enterContext(patch.object(terminal_input, '_captured_draft', return_value=[]))
        self.project = self.enterContext(patch.object(tab_tidy.projects, 'session_project', return_value=('project', 'Test')))
        self.load = self.enterContext(patch.object(helper_tabs, 'load', side_effect=lambda *_: (True, self.record)))
        self.links = self.enterContext(patch.object(tab_tidy.review_links, 'reviewed_by', return_value={}))
        self.enterContext(patch.object(tab_tidy.review_links, 'close'))
        self.enterContext(patch.object(tab_tidy.review_links, 'linked_worker_threads', return_value=set()))
        self.options = self.enterContext(patch.object(helper_tabs, 'read_panes', return_value={}))
        self.audit = self.enterContext(patch.object(audit, 'record'))
        self.enterContext(patch.object(auto_resume, 'forget_pane'))
        self.pending = self.enterContext(patch.object(auto_resume, 'pending_for_pane', return_value=False))
        self.enterContext(patch.object(tab_tidy.helper_close.groups, 'closing', return_value=nullcontext()))
        self.processes = self.enterContext(patch.object(tab_tidy.procinfo, 'table', return_value={22: (1, 'zsh')}))
        self.save_undo = self.enterContext(patch.object(undo, 'capture_safe', return_value={'name': 'Worker'}))
        self.close = self.enterContext(patch.object(undo, 'close_tab', side_effect=lambda *_, close, **kw: close()))
        self.on_kill = Mock()
        self.on_bound_key = Mock(return_value=auto_resume._DONE)
        self.real_choose = terminal_input.menu_choose
        self.choose = self.enterContext(patch.object(terminal_input, 'menu_choose'))
        self.clear = self.enterContext(patch.object(tab_tidy.attention.STORE, 'clear'))

    def run_tmux(self, args, **kwargs):
        self.assertTrue(self.lock.locked())
        verb, fmt = args[1], args[-1]
        if verb == 'display-message' and fmt == '#{pid}:#{start_time}':
            output = '17:30\n'
        elif verb == 'display-message' and fmt == tab_tidy.helper_close.CLOSE_FORMAT:
            output = f'17:30\t%2\t{self.target["tmux_session"]}\t22\n'
        elif verb == 'display-message' and fmt == '#{pane_id}\t#{pane_pid}\t#{pane_current_command}':
            output = '%2\t22\tzsh\n'
        elif verb == 'kill-pane' and args[-2:] == ['-t', '%2']:
            self.on_kill()
            self.events.append('kill')
            output = ''
        elif verb == 'if-shell' and args[2:] == [
                '-F', '#{==:#{pid}:#{start_time},17:30}',
                f"'kill-pane' '-t' '%2' ; display-message -p {auto_resume._DONE}",
                'display-message -p ' + auto_resume._OTHER]:
            self.on_kill()
            self.events.append('kill')
            output = auto_resume._DONE + '\n'
        elif verb == 'if-shell' and args[4].startswith("'send-keys' "):
            self.assertEqual(args[2:4], ['-F', '#{==:#{pid}:#{start_time},17:30}'])
            self.assertEqual(args[5], 'display-message -p ' + auto_resume._OTHER)
            answer = self.on_bound_key(args[4])
            if answer == auto_resume._DONE:
                self.events.append(args[4].split("'")[7])
            output = answer + '\n'
        else:
            self.fail(f'Unexpected tmux command {args}')
        return subprocess.CompletedProcess(args, 0, output, '')

    def write_note(self, pid, name, text):
        self.events.append(('note', pid, name, text))

    @contextmanager
    def screen_write(self, entry, body):
        self.assertTrue(self.lock.locked())
        self.assertIs(entry, self.target)
        self.events.append('screen lock')
        yield

    def act(self, action='close', via='coordinator', pane='%2', **extra):
        return tab_tidy.act({'action': action, 'session': '%1', 'pane': pane}, via=via, lock=self.lock,
                            fresh=self.fresh, run=self.run_tmux, status=self.status, capture=self.capture,
                            timeline=self.timeline, last_turn=self.last_turn, watching=self.watching,
                            user_prompt_at=self.user_prompt_at,
                            web_draft=self.web_draft, write_note=self.write_note, clock=lambda: 0,
                            screen_write=self.screen_write, sleep=lambda _: None, **extra)

    def record_detail(self, outcome):
        rows = [row.kwargs for row in self.audit.call_args_list
                if row.args[0] == 'tab.tidy' and row.kwargs['outcome'] != 'started']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['outcome'], outcome)
        self.assertEqual(rows[0]['caller'], '%1')
        return rows[0]

    def post_web_draft(self, text, at=1, live='%1\n', thread=TARGET_THREAD, agent=None):
        # The browser's chatDraftKey uses the agent only when there is no thread.
        key = json.dumps(['%2', None, agent] if agent else ['%2', thread], separators=(',', ':'))
        self.post_prefs({'drafts': {key: {'text': text, 'at': at}}}, live=live)

    def post_prefs(self, changes, *, live='%1\n'):
        handler = object.__new__(server.Handler)
        handler.command, handler.path = 'POST', '/mobile/api/prefs'
        body = json.dumps({'changes': changes}).encode()
        handler.headers = {'Host': 'localhost', 'Origin': 'http://localhost', 'Content-Length': str(len(body)),
                           'X-Codex-Mobile': '1'}
        handler.rfile = io.BytesIO(body)
        handler.deny = Mock(return_value=False)
        handler.respond = Mock()

        def list_panes(args, **kwargs):
            self.assertEqual(args, [tab_tidy.paths.TMUX, 'list-panes', '-a', '-F', '#{pane_id}'])
            return subprocess.CompletedProcess(args, 0, live, '')

        with patch.object(server.subprocess, 'run', side_effect=list_panes):
            handler.do_POST()
        handler.respond.assert_called_once()
        status, response = handler.respond.call_args.args
        self.assertEqual(status, 200, response)

    def test_prefs_saves_a_late_browser_draft_once_after_the_pane_is_gone(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(prefs_sync, 'FILE', folder / 'prefs.json'))
        self.enterContext(patch.object(tab_tidy.projects, 'root', return_value=folder))
        self.project.return_value = ('a1234567890b', 'Test')
        self.web_draft.return_value = 'original text'
        self.assertEqual(self.act(), {'closed': '%2'})
        write_project_note = tab_tidy.projects.write_note

        def save_note(*args):
            self.assertFalse(prefs_sync.LOCK._is_owned())
            return write_project_note(*args)

        with patch.object(tab_tidy.projects, 'write_note', side_effect=save_note) as write:
            self.post_web_draft('original text')
            self.post_web_draft('new text\n', at=2, live='%1\n%2\n')
            write.assert_not_called()
            self.post_web_draft('new text\n', at=3)
            self.post_web_draft('new text\n', at=4)
        write.assert_called_once()
        project, note, text = write.call_args.args
        self.assertEqual(project, 'a1234567890b')
        self.assertEqual((folder / project / 'notes' / note).read_text(), text)
        self.assertRegex(note, r'^unsent-draft-2-.*-late\.md$')
        self.assertIn('Close requested by Coordinator (%1, coordinator).', text)
        self.assertIn('Reason: late browser draft after close.', text)
        self.assertIn('## Tether message-box draft\n\n```text\nnew text\n\n```', text)
        late = [row.kwargs for row in self.audit.call_args_list
                if row.args[0] == 'tab.tidy' and row.kwargs.get('outcome') == 'late-draft']
        self.assertEqual([row['note'] for row in late], [note])

    def test_prefs_ignores_a_late_draft_of_another_conversation(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(prefs_sync, 'FILE', folder / 'prefs.json'))
        self.enterContext(patch.object(tab_tidy.projects, 'root', return_value=folder))
        self.project.return_value = ('a1234567890b', 'Test')
        self.assertEqual(self.act(), {'closed': '%2'})
        with patch.object(tab_tidy.projects, 'write_note') as write:
            self.post_web_draft('draft of another chat', thread='00000000-0000-4000-8000-000000000009')
            write.assert_not_called()
            self.post_web_draft('draft of the closed chat', at=2)
        write.assert_called_once()

    def use_real_web_drafts(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(prefs_sync, 'FILE', folder / 'prefs.json'))
        self.web_draft.side_effect = server._web_draft

    def test_prefs_saves_late_draft_under_first_run_pending_thread(self):
        self.use_real_web_drafts()
        self.first_run('claude')
        self.target.update(process_start='800', thread='pending-24-800')
        self.assertEqual(self.act(), {'closed': '%2'})
        with patch.object(tab_tidy.projects, 'write_note') as write:
            self.post_web_draft('draft for a different process', thread='pending-24-801')
            write.assert_not_called()
            self.post_web_draft('draft from first run', at=2, thread='pending-24-800')
        write.assert_called_once()
        self.assertIn('draft from first run', write.call_args.args[2])

    def test_prefs_saves_late_draft_under_crashed_helpers_launch_agent(self):
        self.use_real_web_drafts()
        self.shell()
        self.record['agent'] = 'codex'
        self.assertEqual(self.act(), {'closed': '%2'})
        with patch.object(tab_tidy.projects, 'write_note') as write:
            self.post_web_draft('draft from the wrong agent', agent='claude')
            write.assert_not_called()
            self.post_web_draft('draft from before the crash', at=2, agent='codex')
        write.assert_called_once()
        self.assertIn('draft from before the crash', write.call_args.args[2])

    def test_prefs_ignores_unchanged_scoped_draft_when_close_note_used_other_key(self):
        self.use_real_web_drafts()
        self.post_web_draft('older draft of the closed chat')
        self.post_web_draft('newer draft of another chat', at=3, thread=CALLER_THREAD)
        self.assertEqual(self.act(), {'closed': '%2'})
        self.assertIn('newer draft of another chat', self.events[0][3])
        with patch.object(tab_tidy.projects, 'write_note') as write:
            self.post_prefs({'theme': 'dark'})
            write.assert_not_called()

    def test_edit_of_scoped_draft_during_undo_capture_refuses_close(self):
        self.use_real_web_drafts()
        self.post_web_draft('older draft of the closed chat')
        self.post_web_draft('newer draft of another chat', at=3, thread=CALLER_THREAD)
        self.save_undo.side_effect = lambda *_: self.post_web_draft('edited draft of the closed chat', at=2)
        with self.assertRaisesRegex(helper_tabs.Stale, 'drafts changed'):
            self.act()
        self.on_kill.assert_not_called()

    def test_prefs_ignores_a_late_draft_after_ten_minutes(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(prefs_sync, 'FILE', folder / 'prefs.json'))
        now = Mock(return_value=100)
        with own_time(tab_tidy, monotonic=now), patch.object(tab_tidy.projects, 'write_note') as write:
            self.assertEqual(self.act(), {'closed': '%2'})
            now.return_value = 700
            self.post_web_draft('too late')
            write.assert_not_called()

    def test_prefs_save_survives_a_late_note_write_error_and_can_retry(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(prefs_sync, 'FILE', folder / 'prefs.json'))
        self.assertEqual(self.act(), {'closed': '%2'})
        with (patch.object(tab_tidy.projects, 'write_note', side_effect=[OSError('read only'), None]) as write,
              redirect_stderr(io.StringIO()) as errors):
            self.post_web_draft('late text')
            self.assertEqual(server._web_draft('%2'), 'late text')
            self.assertIn('Could not save late browser draft for %2: read only', errors.getvalue())
            self.post_web_draft('late text', at=2)
        self.assertEqual(write.call_count, 2)

    def shell(self):
        self.target.update(agent='shell', thread=None, agent_version=None, owner_pid=None)
        self.status.return_value = {'state': 'Unavailable'}

    def first_run(self, agent):
        self.target.update(agent=agent, thread=None, pending_conversation=True,
                           agent_version={'claude': '2.1.337', 'antigravity': '1.6.4'}.get(agent, '0.172.0'))
        self.record.update(helper_thread=None)
        self.status.return_value = {'state': 'Input needed' if agent == 'codex' else 'Approval'}
        self.capture.return_value = {'claude': trust, 'antigravity': agy_trust, 'codex': center}[agent]()

    def app_signin(self):
        self.target.update(agent='codex', agent_version='0.172.0', codex_binding='open')
        self.status.return_value = {'state': 'Input needed'}
        self.capture.return_value = signin()

    def test_coordinator_closes_finished_idle_and_records_proof(self):
        self.record = None  # This can be an ordinary agent tab.
        self.assertEqual(self.act(), {'closed': '%2'})
        self.assertEqual(self.events, ['kill'])
        self.assertEqual(self.capture.call_count, 2)
        self.assertEqual(self.draft.call_count, 2)
        self.assertTrue(all(call.args[2] == 'ready' and call.kwargs == {'read_only': True, 'exact': True, 'pane_width': None}
                            for call in self.draft.call_args_list))
        detail = self.record_detail('done')
        self.assertEqual((detail['authority'], detail['case'], detail['agent'], detail['version'], detail['digest']),
                         ('coordinator', 'idle', 'claude', '2.1.337', helper_tabs.digest('ready')))
        self.audit.assert_any_call('tab.close', 'Closed tab Worker', pane='%2')

    def test_coordinator_accepts_a_bound_done_mark(self):
        self.timeline.return_value = {}
        self.options.return_value = {'%2': helper_tabs.PaneOptions(record=None, done=TARGET_THREAD, done_at='1')}
        self.assertEqual(self.act(), {'closed': '%2'})

    def test_coordinator_refuses_an_undated_or_invalid_done_mark(self):
        self.timeline.return_value = {}
        for done_at in ('', 'invalid', 'inf', 'nan', None):
            with self.subTest(done_at=done_at):
                self.options.return_value = {'%2': helper_tabs.PaneOptions(record=None, done=TARGET_THREAD,
                                                                          done_at=done_at)}
                with self.assertRaisesRegex(RuntimeError, 'cannot confirm that tab finished'):
                    self.act()
        self.close.assert_not_called()

    def test_coordinator_refuses_when_latest_user_prompt_is_newer_than_finished(self):
        self.user_prompt_at.return_value = 11
        with self.assertRaisesRegex(RuntimeError, 'cannot confirm that tab finished'):
            self.act()
        self.close.assert_not_called()

    def test_coordinator_refuses_when_a_user_message_follows_the_last_reply(self):
        messages = [{'role': 'user', 'text': 'Do the work'},
                    {'role': 'assistant', 'text': 'Work finished.\nNeeds you: no', 'worked_ms': 5},
                    {'role': 'user', 'text': 'Check the second case'},
                    {'role': 'assistant', 'phase': 'commentary', 'text': 'I will check'}]
        self.last_turn.side_effect = server.last_turn
        with patch.object(server, 'snapshot', return_value={'thread': TARGET_THREAD, 'messages': messages}):
            with self.assertRaisesRegex(RuntimeError, 'cannot confirm that tab finished'):
                self.act()
            self.close.assert_not_called()
            messages.append({'role': 'assistant', 'phase': 'final_answer', 'text': 'Second case passes.', 'worked_ms': 7})
            self.assertEqual(self.act(), {'closed': '%2'})

    def test_coordinator_refuses_a_turn_without_the_agents_end_record(self):
        # Codex turn_aborted (and a Claude interrupt) leave no worked_ms; Codex adds a notice after the prose.
        prose = {'id': '4', 'role': 'assistant', 'text': 'Partial answer.\nNeeds you: no'}
        aborted = [{'role': 'user', 'text': 'Do the work'}, prose,
                   {'id': '5', 'role': 'assistant', 'kind': 'notice', 'text': 'Turn interrupted.'}]
        self.last_turn.side_effect = server.last_turn
        for messages in (aborted, aborted[:2], [*aborted[:1], dict(prose, worked_ms=3), aborted[2]]):
            with self.subTest(messages=messages), patch.object(
                    server, 'snapshot', return_value={'thread': TARGET_THREAD, 'messages': messages}):
                with self.assertRaisesRegex(RuntimeError, 'cannot confirm that tab finished'):
                    self.act()
                self.close.assert_not_called()

    def test_after_a_restart_the_transcript_proves_the_finish(self):
        # B1984: the restarted server saw the tab only as Idle, so it has no finish time.
        self.enterContext(patch.object(server, 'TRANSITIONS', {}))
        server.track('%2', 'Idle')
        self.timeline.side_effect = server.timeline
        self.last_turn.side_effect = server.last_turn
        asked = {'role': 'user', 'text': 'Do the work', 'time': '2026-12-30T06:00:00Z'}
        done = {'role': 'assistant', 'text': 'Work finished.\nNeeds you: no', 'time': '2026-12-30T06:10:00Z', 'worked_ms': 5}
        ended = server.activity.stamp(done['time'])
        refused = (('no end record', [asked, {key: done[key] for key in ('role', 'text', 'time')}], 0),
                   ('open question', [asked, dict(done, text='Which one?\nNeeds you: yes')], 0),
                   ('message after the reply', [asked, done, dict(asked, time='2026-12-30T06:20:00Z')], 0),
                   ('newer user prompt', [asked, done], ended + 1),
                   ('no reply time', [asked, dict(done, time=None)], 0))
        with patch.object(server, 'snapshot') as snapshot:
            for reason, messages, user_at in refused:
                snapshot.return_value = {'thread': TARGET_THREAD, 'messages': messages}
                self.user_prompt_at.return_value = user_at
                with self.subTest(reason=reason), self.assertRaisesRegex(RuntimeError, 'cannot confirm that tab finished'):
                    self.act()
            self.close.assert_not_called()
            snapshot.return_value = {'thread': TARGET_THREAD, 'messages': [asked, done]}
            self.user_prompt_at.return_value = server.activity.stamp(asked['time'])
            self.assertEqual(self.act(), {'closed': '%2'})

    def test_coordinator_refuses_done_mark_older_than_user_prompt(self):
        self.options.return_value = {'%2': helper_tabs.PaneOptions(record=None, done=TARGET_THREAD, done_at='12')}
        self.user_prompt_at.return_value = 13
        self.last_turn.return_value = {'text': 'Please choose.\nNeeds you: yes'}
        with self.assertRaisesRegex(RuntimeError, 'cannot confirm that tab finished'):
            self.act()
        self.close.assert_not_called()

    def test_coordinator_accepts_done_mark_after_user_prompt(self):
        self.options.return_value = {'%2': helper_tabs.PaneOptions(record=None, done=TARGET_THREAD, done_at='12')}
        self.user_prompt_at.return_value = 11
        self.last_turn.return_value = {'text': 'Please choose.\nNeeds you: yes'}
        self.assertEqual(self.act(), {'closed': '%2'})
        self.assertEqual(self.user_prompt_at.call_count, 2)

    def test_coordinator_refuses_when_done_mark_cannot_be_verified(self):
        self.options.return_value = {'%2': helper_tabs.PaneOptions(record=None, done=TARGET_THREAD, done_at='12')}
        for error in (injected_prompts.ProvenanceUnknown(at=13), injected_prompts.ReceiptsUnreadable()):
            with self.subTest(error=type(error)), self.assertRaisesRegex(RuntimeError, 'cannot confirm that tab finished'):
                self.user_prompt_at.side_effect = error
                self.act()
        self.close.assert_not_called()

    def test_coordinator_closes_crashed_helper(self):
        self.shell()
        self.assertEqual(self.act(), {'closed': '%2'})
        self.assertEqual(self.events, ['kill'])
        self.assertEqual(self.record_detail('done')['case'], 'crashed')
        self.assertEqual(self.processes.call_count, 2)
        self.assertTrue(all(call.kwargs['fresh'] for call in self.processes.call_args_list))
        self.draft.assert_not_called()

    def test_owner_saves_web_draft_from_crashed_helper(self):
        self.shell()
        self.web_draft.return_value = 'unsent web text'
        self.assertEqual(self.act(via='owner'), {'closed': '%2'})
        self.draft.assert_not_called()
        self.assertIn('unsent web text', self.events[0][3])
        self.assertEqual(self.events[1], 'kill')
        self.assertEqual(self.record_detail('done')['case'], 'crashed')

    def test_owner_and_coordinator_close_verified_first_run_on_each_agent(self):
        for via in ('owner', 'coordinator'):
            for agent in ('claude', 'codex', 'antigravity'):
                with self.subTest(via=via, agent=agent):
                    self.events.clear()
                    self.audit.reset_mock()
                    self.first_run(agent)
                    self.assertEqual(self.act(via=via), {'closed': '%2'})
                    self.assertEqual(self.events, ['kill'])
                    detail = self.record_detail('done')
                    self.assertEqual((detail['case'], detail['authority']), ('first-run', via))
                    self.assertIsNotNone(detail['screen'])
                    self.assertIsNotNone(detail['digest'])
        self.draft.assert_not_called()

    def test_authority_refusals_include_audit(self):
        for title, change, pane, error in [
                ('no coordinator mark', lambda: self.caller.pop('coordinator'), '%2', 'not the coordinator'),
                ('another session', lambda: self.target.update(tmux_session='$2'), '%2', 'not the coordinator'),
                ('caller', lambda: None, '%1', 'That is this tab'),
                ('target coordinator', lambda: self.target.update(coordinator='needs'), '%2', 'is a coordinator'),
                ('crashed coordinator', lambda: self.target.update(agent='shell', coordinator='all'), '%2', 'is a coordinator'),
                ('live reviewer', lambda: self.links.configure_mock(return_value={'%7': ['%2']}), '%2',
                 'stop --worker %7 --reviewer %2'),
                ('gone', lambda: None, '%9', 'has ended')]:
            with self.subTest(title=title):
                original = self.target.copy()
                self.caller['coordinator'] = 'all'
                self.audit.reset_mock()
                change()
                with self.assertRaisesRegex(ValueError, error):
                    self.act(pane=pane)
                self.assertEqual(self.record_detail('refused')['target'], pane)
                self.target.clear()
                self.target.update(original)
        self.close.assert_not_called()
        self.capture.assert_not_called()

    def test_shell_requires_a_start_record_no_child_and_no_pending_resume(self):
        self.shell()
        record = self.record
        for placement in (None, dict(record, owner_pane='%2', moved_by='user')):
            self.record = placement
            with self.subTest(record=placement), self.assertRaisesRegex(RuntimeError, 'no Tether helper start record'):
                self.act()
        self.record = record
        self.processes.return_value[42] = (22, 'dev-server')
        with self.assertRaisesRegex(RuntimeError, 'only an idle shell'):
            self.act()
        del self.processes.return_value[42]
        self.pending.return_value = True
        with self.assertRaisesRegex(pane_transition.Conflict, 'pending resume'):
            self.act()
        lease = pane_transition.claim('%2', pane_transition.WAKING, 5)
        try:
            with self.assertRaisesRegex(pane_transition.Conflict, 'waking'):
                self.act()
        finally:
            lease.release()
        self.close.assert_not_called()

    def test_close_refuses_first_run_with_a_conversation(self):
        self.first_run('codex')
        self.target.update(thread=TARGET_THREAD, pending_conversation=False)
        with self.assertRaisesRegex(RuntimeError, 'already has a conversation'):
            self.act()
        self.close.assert_not_called()

    def test_close_refuses_command_center_when_discovery_found_a_conversation(self):
        for name in CENTERS_WITH_BACK + ('no_thread_120.ansi',):
            with self.subTest(name=name):
                self.first_run('codex')
                self.target['codex_unresolved'] = True
                self.capture.return_value = center(name)
                with self.assertRaisesRegex(RuntimeError, 'That tab already has a conversation.'):
                    self.act()
        self.target.update(codex_unresolved=False, codex_candidates=[TARGET_THREAD])
        with self.assertRaisesRegex(RuntimeError, 'That tab already has a conversation.'):
            self.act()
        self.close.assert_not_called()
        self.on_kill.assert_not_called()

    def test_close_of_the_first_run_command_center_skips_only_another_folders_threads(self):
        # B1374: the shared daemon holds a VS Code thread of another folder. The center without "esc back" comes before
        # any session, so that thread is not this pane's: the check in agents.foreign_candidates_only decides.
        for foreign in (False, True):
            with self.subTest(foreign=foreign), patch.object(tab_tidy.agents, 'foreign_candidates_only',
                                                             return_value=foreign) as check:
                self.first_run('codex')
                self.target.update(codex_unresolved=True, codex_candidates=[TARGET_THREAD])
                if foreign:
                    self.assertEqual(self.act(), {'closed': '%2'})
                else:
                    with self.assertRaisesRegex(RuntimeError, 'That tab already has a conversation.'):
                        self.act()
                    self.close.assert_not_called()
                self.assertEqual(check.call_args.args[0]['id'], '%2')
        # a center with "esc back" has a conversation behind it: no check skips it
        with patch.object(tab_tidy.agents, 'foreign_candidates_only', return_value=True) as check:
            self.capture.return_value = center(CENTERS_WITH_BACK[0])
            with self.assertRaisesRegex(RuntimeError, 'That tab already has a conversation.'):
                self.act()
            check.assert_not_called()

    def rate_nudge(self):
        self.target.update(agent='codex', agent_version='0.172.0', codex_binding='open')
        self.status.return_value = {'state': 'Input needed'}
        self.capture.side_effect = lambda *_, **__: 'ready' if self.choose.called else nudge()

    def test_close_keeps_the_model_on_the_rate_nudge_then_closes(self):
        # B1214: a tab on Codex's rate-limit model question can still close. Only "Keep current model" is picked.
        self.rate_nudge()
        self.choose.side_effect = lambda *a, **kw: self.status.configure_mock(return_value={'state': 'Idle'})
        self.assertEqual(self.act(), {'closed': '%2'})
        menu = terminal_input.verified_numbered_menu(self.target, nudge(), dialog='rate-nudge')
        args, kwargs = self.choose.call_args
        self.assertEqual(args, (self.target, 2))
        kwargs.pop('run')
        self.assertEqual(kwargs, dict(label='Keep current model', revision=terminal_input.menu_digest(menu),
                                      dialog='rate-nudge'))
        self.assertEqual(self.events, ['screen lock', 'kill'])
        self.assertEqual(self.record_detail('done')['case'], 'idle')

    def test_close_on_the_rate_nudge_refuses_when_the_input_box_does_not_return(self):
        self.rate_nudge()
        with self.assertRaisesRegex(RuntimeError, 'input box did not come back'):
            self.act()
        self.choose.assert_called_once()
        self.close.assert_not_called()
        self.assertEqual(self.record_detail('refused')['screen'], 'codex-rate-nudge')

    def test_close_that_will_refuse_presses_no_key_on_the_rate_nudge(self):
        # A close that will refuse must not write to the terminal: these checks need no screen and run first.
        cases = (
            ('viewed', lambda: self.watching.configure_mock(return_value=True), 'Someone views that tab'),
            ('unresolved', lambda: self.target.update(codex_unresolved=True), 'already has a conversation'),
            ('no conversation', lambda: self.target.update(thread=None), 'cannot confirm that tab'),
            ('not finished', lambda: self.last_turn.configure_mock(return_value={'text': 'Pick one?\nNeeds you: yes'}),
             'cannot confirm that tab finished'),
        )
        for name, change, message in cases:
            with self.subTest(case=name):
                self.setUp()
                self.rate_nudge()
                change()
                with self.assertRaisesRegex(RuntimeError, message):
                    self.act()
                self.choose.assert_not_called()
                self.close.assert_not_called()
                self.assertEqual(self.events, [])
                self.assertEqual(self.record_detail('refused')['screen'], 'codex-rate-nudge')

    def test_close_presses_no_key_when_the_tab_changed_before_the_lock(self):
        self.rate_nudge()
        self.fresh.side_effect = (self.entries, [self.caller, dict(self.target, owner_pid=42)])
        with self.assertRaisesRegex(helper_tabs.Stale, 'The tab changed'):
            self.act()
        self.choose.assert_not_called()
        self.assertEqual(self.events, [])

    def test_close_presses_no_key_when_its_caller_or_authority_changed_before_the_lock(self):
        other = dict(self.caller, thread='99999999-9999-4999-8999-999999999999')
        later = dict(self.record, sent_at=2)
        for name, entries, records in (('caller', [other, self.target], [self.record, self.record]),
                                       ('caller gone', [self.target], [self.record, self.record]),
                                       ('helper record', self.entries, [self.record, later])):
            with self.subTest(name):
                self.setUp()
                self.rate_nudge()
                if name != 'helper record':
                    entries = [entry if entry['id'] == '%1' else self.target for entry in entries]
                self.fresh.side_effect = (self.entries, entries)
                self.load.side_effect = [(True, record) for record in records]
                with self.assertRaisesRegex(helper_tabs.Stale, 'The tab changed'):
                    self.act()
                self.choose.assert_not_called()
                self.assertEqual(self.events, [])

    def test_close_saves_no_draft_note_for_a_tab_that_ended_before_the_lock(self):
        self.draft.return_value = ['half a message']
        self.web_draft.return_value = 'half a message'
        reads = []

        def reread(entries, panes):
            reads.append((entries, panes))
            return [self.caller]
        with patch.object(self, 'write_note') as note, self.assertRaisesRegex(ValueError, 'ended'):
            self.act(reread=reread)
        self.assertEqual(reads, [(self.entries, ['%1', '%2'])])
        note.assert_not_called()
        self.close.assert_not_called()

    def test_close_presses_no_key_on_a_changed_rate_nudge(self):
        self.rate_nudge()
        changed = nudge().replace('Keep current model (never show again)', 'Keep current model (never ask again) ')
        self.capture.side_effect = lambda *_, **__: changed
        with self.assertRaises(RuntimeError):
            self.act()
        self.choose.assert_not_called()
        self.close.assert_not_called()

    def test_dismiss_on_the_rate_nudge_picks_keep_current_model(self):
        self.rate_nudge()
        self.assertEqual(self.act(action='dismiss'), {'accepted': True})
        self.assertEqual(self.choose.call_args.args, (self.target, 2))
        self.assertEqual(self.choose.call_args.kwargs['label'], 'Keep current model')
        self.assertEqual(self.record_detail('done')['screen'], 'codex-rate-nudge')

    def test_close_refuses_signin_with_dismiss_instruction(self):
        self.app_signin()
        with self.assertRaisesRegex(RuntimeError, 'dismiss --pane %2'):
            self.act()
        detail = self.record_detail('refused')
        self.assertEqual((detail['screen'], detail['version']), ('codex-app-signin', '0.172.0'))
        self.close.assert_not_called()

    def test_close_refuses_idleness_without_finish_and_questions(self):
        for finished, reply in ((None, 'Work finished.'), (float('inf'), 'Work finished.'),
                                ('10', 'Work finished.'), (10, 'Please choose.\nNeeds you: yes'), (10, '')):
            with self.subTest(finished=finished, reply=reply):
                self.timeline.return_value = {'finished': finished}
                self.last_turn.return_value = {'text': reply}
                with self.assertRaisesRegex(RuntimeError, 'cannot confirm that tab finished'):
                    self.act()
        self.close.assert_not_called()

    def test_close_refuses_working_or_viewed_tab(self):
        self.first_run('claude')
        self.status.return_value = {'state': 'Working'}
        with self.assertRaisesRegex(RuntimeError, 'That tab is working'):
            self.act()
        self.target.update(thread=TARGET_THREAD, pending_conversation=False)
        self.status.return_value = {'state': 'Idle'}
        self.capture.return_value = 'ready'
        self.watching.return_value = True
        with self.assertRaisesRegex(RuntimeError, 'views that tab'):
            self.act()
        # A coordinator also leaves a viewed first-run tab alone: the user may be about to answer it.
        self.first_run('claude')
        with self.assertRaisesRegex(RuntimeError, 'views that tab'):
            self.act()
        self.close.assert_not_called()

    def test_close_refuses_unreadable_terminal_or_web_draft(self):
        self.draft.side_effect = RuntimeError('no input box')
        with self.assertRaisesRegex(RuntimeError, 'could not read the unsent drafts'):
            self.act()
        self.draft.side_effect = None
        self.web_draft.side_effect = OSError('preferences malformed')
        with self.assertRaisesRegex(RuntimeError, 'could not read the unsent drafts'):
            self.act()
        self.close.assert_not_called()

    def test_writes_one_note_with_both_drafts_before_close(self):
        self.draft.side_effect = self.real_draft
        self.capture.return_value = read('claude_2.1.337_idle', 'draft_60col.ansi').replace(
            'keep this draft', 'terminal draft ```   ')
        self.web_draft.return_value = 'web draft\n'
        self.assertEqual(self.act(), {'closed': '%2'})
        [(event, pid, note, text), kill] = self.events
        self.assertEqual((event, pid, kill), ('note', 'project', 'kill'))
        self.assertEqual(note, 'unsent-draft-2-19700101-000000.md')
        self.assertTrue(text.startswith('# Unsent draft from tab Worker\n'))
        self.assertIn('Coordinator (%1, coordinator)', text)
        self.assertIn(TARGET_THREAD, text)
        self.assertIn('````text\nterminal draft ```\n````', text)
        self.assertIn('```text\nweb draft\n\n```', text)
        detail = self.record_detail('done')
        self.assertEqual(detail['note'], note)
        self.assertNotIn('draft\n', str(detail))
        self.assertNotIn('terminal draft', str(detail))
        self.assertNotIn('web draft', str(detail))

    def test_refuses_terminal_draft_that_takes_multiple_rows(self):
        self.draft.side_effect = self.real_draft
        for name in ('soft_wrap.ansi', 'hard_newline.ansi', 'long_token.ansi'):
            with self.subTest(name=name):
                self.capture.return_value = read('claude_2.1.336_wrapped_draft', name)
                with self.assertRaisesRegex(RuntimeError, 'unsent terminal draft that Tether cannot copy exactly'):
                    self.act()
        self.assertEqual(self.events, [])
        self.close.assert_not_called()

    def test_refuses_indentation_and_paste_or_image_placeholders(self):
        self.draft.side_effect = self.real_draft
        claude = read('claude_2.1.337_idle', 'draft_60col.ansi')
        codex = read('codex_0.170.0_restart', 'idle.ansi').replace(
            '\x1b[2mAsk Codex to do anything\x1b[0m', '[Pasted Content 1234 chars]')
        for agent, frame in (
                ('claude', claude.replace('keep this draft', '   leading spaces')),
                ('claude', claude.replace('keep this draft', 'Review [Pasted text #1 +12 lines]')),
                ('claude', claude.replace('keep this draft', '[Image #1]')),
                ('codex', codex),
                ('codex', codex.replace('[Pasted Content 1234 chars]', '\x1b[2m[Image #12]\x1b[0m'))):
            with self.subTest(agent=agent, frame=frame[-400:]):
                self.target.update(agent=agent, codex_binding='open')
                self.capture.return_value = frame
                with self.assertRaisesRegex(RuntimeError, 'unsent terminal draft that Tether cannot copy exactly'):
                    self.act()
        self.assertEqual(self.events, [])
        self.close.assert_not_called()

    def test_codex_frame_close_needs_the_width_of_its_own_capture(self):
        # B1323 review r3 #4: the close itself, not only its draft helper, refuses a Codex 0.177.3 frame whose rules
        # do not span the width from the same capture, or a capture without that width. No kill on a refusal.
        self.draft.side_effect = self.real_draft
        self.target.update(agent='codex', codex_binding='open', agent_version='0.177.3')
        idle = read('codex_0.177.3_composer', 'idle-60.ansi').rstrip('\n') + '\n'
        short = idle.replace('─' * 60, '─' * 59)
        self.assertEqual(short.count('─' * 59), 2)
        for case, screen in (('short rules, no width', short), ('no width', idle),
                             ('short rules', short + 'tether-width=60\n'), ('wider pane', idle + 'tether-width=61\n')):
            with self.subTest(case):
                self.capture.return_value = screen
                with self.assertRaisesRegex(RuntimeError, 'could not read the unsent drafts'):
                    self.act()
        self.assertEqual(self.events, [])
        self.close.assert_not_called()
        self.capture.return_value = idle + 'tether-width=60\n'
        self.assertEqual(self.act(), {'closed': '%2'})
        self.assertEqual(self.events, ['kill'])

    def test_refuses_missing_project_or_failed_note_write(self):
        self.web_draft.return_value = 'unsent text'
        self.project.return_value = (None, 'Test')
        with self.assertRaisesRegex(RuntimeError, 'could not save the unsent drafts'):
            self.act()
        self.project.return_value = ('project', 'Test')
        with patch.object(self, 'write_note', side_effect=OSError('read only')):
            with self.assertRaisesRegex(RuntimeError, 'could not save the unsent drafts'):
                self.act()
        self.assertEqual(self.events, [])
        self.close.assert_not_called()

    def test_screen_changes_during_undo_prevent_the_kill(self):
        self.first_run('claude')
        self.capture.side_effect = (trust(), prompt_actions.plain(trust()).replace('No, exit', 'No, continue'))
        with self.assertRaises(helper_tabs.Stale):
            self.act()
        self.assertEqual(self.events, [])
        detail = self.record_detail('refused')
        self.assertEqual(detail['case'], 'first-run')
        self.assertEqual(detail['version'], '2.1.337')
        self.assertIsNotNone(detail['digest'])

    def test_new_web_draft_after_capture_prevents_the_kill(self):
        unscoped = iter(('', 'new text'))
        self.web_draft.side_effect = lambda pane, scope=None: '' if scope is not None else next(unscoped)
        with self.assertRaisesRegex(helper_tabs.Stale, 'drafts changed'):
            self.act()
        self.assertEqual(self.events, [])

    def test_prefs_lock_covers_final_web_draft_read_and_kill(self):
        def can_save():
            if prefs_sync.LOCK.acquire(blocking=False):
                prefs_sync.LOCK.release()
                return True
            return False

        with ThreadPoolExecutor(max_workers=1) as pool:
            lock_checks = []

            def web_draft(pane, scope=None):
                lock_checks.append(pool.submit(can_save).result(timeout=2))
                return ''

            self.web_draft.side_effect = web_draft
            self.on_kill.side_effect = lambda: lock_checks.append(pool.submit(can_save).result(timeout=2))
            self.assertEqual(self.act(), {'closed': '%2'})
            self.assertEqual(lock_checks, [True, True, False, False, False])
            self.assertTrue(pool.submit(can_save).result(timeout=2))

    def test_prefs_lock_timeout_refuses_close(self):
        with patch.object(prefs_sync, 'LOCK') as lock:
            lock.acquire.return_value = False
            with self.assertRaisesRegex(helper_tabs.Stale, 'Tether is saving a draft for that tab. Try again.'):
                self.act()
            lock.acquire.assert_called_once_with(timeout=2)
            lock.release.assert_not_called()
        self.assertEqual(self.events, [])

    def test_close_and_dismiss_refuse_when_start_audit_fails(self):
        self.audit.side_effect = lambda *args, **detail: None if detail.get('outcome') == 'started' else {}
        self.web_draft.return_value = 'unsent text'
        with self.assertRaisesRegex(RuntimeError, 'Tether could not write the audit record, so it made no change.'):
            self.act()
        self.assertEqual(self.events, [])
        self.app_signin()
        with self.assertRaisesRegex(RuntimeError, 'Tether could not write the audit record, so it made no change.'):
            self.act('dismiss')
        self.close.assert_not_called()
        self.on_kill.assert_not_called()
        self.choose.assert_not_called()
        self.assertEqual([row.kwargs['outcome'] for row in self.audit.call_args_list],
                         ['started', 'refused', 'started', 'refused'])

    def test_start_audit_precedes_note_and_kill_and_final_audit_names_the_note(self):
        outcomes = []

        def record(kind, summary, **detail):
            if kind == 'tab.tidy':
                outcomes.append((detail['outcome'], detail['note']))
            return {}

        self.web_draft.return_value = 'unsent text'
        self.audit.side_effect = record
        self.write_note = lambda pid, name, text: outcomes.append(('note', name))
        self.on_kill.side_effect = lambda: outcomes.append('kill')
        self.assertEqual(self.act(), {'closed': '%2'})
        note = 'unsent-draft-2-19700101-000000.md'
        self.assertEqual(outcomes, [('started', None), ('note', note), 'kill', ('done', note)])

    def test_interrupted_close_audits_unknown_outcome(self):
        self.close.side_effect = undo.CloseInterrupted('Close uncertain', [], 'checkpoint', 'Closed tab Worker',
                                                      unknown=['Worker'])
        with self.assertRaises(undo.CloseInterrupted):
            self.act()
        self.assertEqual(self.record_detail('unknown')['error'], 'Close uncertain')

    def test_dismiss_audits_value_error_as_refused_and_tmux_timeout_as_unknown(self):
        self.app_signin()
        self.choose.side_effect = ValueError('Invalid selection')
        with self.assertRaises(ValueError):
            self.act('dismiss')
        self.assertEqual(self.record_detail('refused')['error'], 'Invalid selection')

        def lose_key_ack(entry, choice, *, run, **_):
            args = [tab_tidy.paths.TMUX, 'send-keys', '-t', '%2', 'Enter']
            run(args)
            raise subprocess.TimeoutExpired(args, 5)

        self.audit.reset_mock()
        self.events.clear()
        self.choose.side_effect = lose_key_ack
        with self.assertRaises(subprocess.TimeoutExpired):
            self.act('dismiss')
        self.record_detail('unknown')
        self.assertEqual(self.events, ['screen lock', 'Enter'])

    def test_dismiss_binds_keys_to_the_checked_server(self):
        self.app_signin()

        def choose(entry, choice, *, run, **_):
            for key in ('Down', 'Enter'):
                run([tab_tidy.paths.TMUX, 'send-keys', '-t', '%2', key], check=True)

        self.choose.side_effect = choose
        self.assertEqual(self.act('dismiss'), {'accepted': True})
        self.assertEqual([call.args[0] for call in self.on_bound_key.call_args_list], [
            f"'send-keys' '-t' '%2' '{key}' ; display-message -p {auto_resume._DONE}"
            for key in ('Down', 'Enter')])

    def test_dismiss_refuses_when_the_bound_key_would_hit_a_replacement_server(self):
        self.app_signin()
        self.choose.side_effect = lambda entry, choice, *, run, **_: run(
            [tab_tidy.paths.TMUX, 'send-keys', '-t', '%2', 'Enter'], check=True)
        self.on_bound_key.return_value = auto_resume._OTHER
        with self.assertRaisesRegex(helper_tabs.Stale, 'The tmux server changed. Check the tab again.'):
            self.act('dismiss')
        self.record_detail('refused')
        self.assertEqual(self.events, ['screen lock'])
        self.clear.assert_not_called()

    def test_dismiss_reports_unknown_if_a_key_ran_before_server_replacement(self):
        self.app_signin()

        def choose(entry, choice, *, run, **_):
            for key in ('Down', 'Enter'):
                run([tab_tidy.paths.TMUX, 'send-keys', '-t', '%2', key], check=True)

        self.choose.side_effect = choose
        self.on_bound_key.side_effect = (auto_resume._DONE, auto_resume._OTHER)
        with self.assertRaisesRegex(helper_tabs.Stale, 'The tmux server changed. Check the tab again.'):
            self.act('dismiss')
        self.record_detail('unknown')
        self.assertEqual(self.events, ['screen lock', 'Down'])
        self.clear.assert_not_called()

    def test_dismiss_refuses_when_the_server_identity_is_unavailable(self):
        self.app_signin()
        with patch.object(auto_resume, 'server_id', return_value=('unknown', None)):
            with self.assertRaisesRegex(helper_tabs.Stale, 'Tether cannot confirm the tmux server.'):
                self.act('dismiss')
        self.record_detail('refused')
        self.capture.assert_not_called()
        self.choose.assert_not_called()

    def test_dismiss_records_whether_a_lost_server_may_have_received_the_key(self):
        self.app_signin()
        self.choose.side_effect = lambda entry, choice, *, run, **_: run(
            [tab_tidy.paths.TMUX, 'send-keys', '-t', '%2', 'Enter'], check=True)
        run_tmux = self.run_tmux
        for error, outcome in (('no server running on private socket', 'refused'), ('lost server', 'unknown')):
            def lost_server(args, **kwargs):
                if args[1] == 'if-shell':
                    return subprocess.CompletedProcess(args, 1, '', error)
                return run_tmux(args, **kwargs)

            with self.subTest(error=error), patch.object(self, 'run_tmux', side_effect=lost_server):
                self.audit.reset_mock()
                with self.assertRaisesRegex(helper_tabs.Stale, 'The tmux server changed. Check the tab again.'):
                    self.act('dismiss')
                self.record_detail(outcome)
        self.clear.assert_not_called()

    def test_revoked_authority_after_capture_prevents_the_kill(self):
        self.links.side_effect = ({}, {'%7': ['%2']})
        with self.assertRaisesRegex(helper_tabs.Stale, 'That tab is a reviewer'):
            self.act()
        self.assertEqual(self.events, [])

    def test_changed_pane_identity_or_shell_children_prevent_the_kill(self):
        self.shell()
        self.fresh.side_effect = (self.entries, [self.caller, dict(self.target, pane_pid=42)])
        with self.assertRaisesRegex(helper_tabs.Stale, 'The helpers changed'):
            self.act()
        self.fresh.side_effect = None
        self.processes.side_effect = ({22: (1, 'zsh')}, {22: (1, 'zsh'), 77: (22, 'dev-server')})
        with self.assertRaisesRegex(helper_tabs.Stale, 'only an idle shell'):
            self.act()
        self.assertEqual(self.events, [])

    def test_dismiss_calls_only_verified_menu_back_and_clears_attention(self):
        self.app_signin()
        for via in ('coordinator', 'owner'):
            with self.subTest(via=via):
                self.audit.reset_mock()
                self.choose.reset_mock()
                self.clear.reset_mock()
                self.assertEqual(self.act(action='dismiss', via=via), {'accepted': True})
                menu = terminal_input.verified_numbered_menu(self.target, signin(), dialog='app-signin')
                self.choose.assert_called_once()
                args, kwargs = self.choose.call_args
                self.assertEqual(args, (self.target, 2))
                self.assertTrue(callable(kwargs.pop('run')))
                self.assertEqual(kwargs, dict(label='Back', revision=terminal_input.menu_digest(menu), dialog='app-signin'))
                self.clear.assert_called_once_with('%2', TARGET_THREAD)
                self.assertEqual(self.record_detail('done')['screen'], 'codex-app-signin')
        self.assertEqual(self.events, ['screen lock', 'screen lock'])
        self.close.assert_not_called()

    def test_dismiss_menu_change_is_unknown_only_after_a_key(self):
        self.app_signin()
        self.choose.side_effect = lambda *args, **kw: self.real_choose(*args, **kw, sleep=lambda _: None)
        initial = signin()
        changed = initial.replace('2. Back', '2. Continue')
        for frames, outcome, events in (
                ((initial, changed), 'refused', ['screen lock']),
                ((initial, initial, changed), 'unknown', ['screen lock', 'Down'])):
            with (self.subTest(outcome=outcome), patch.object(terminal_input, 'verify'),
                  patch.object(terminal_input, 'capture', side_effect=frames)):
                self.events.clear()
                self.audit.reset_mock()
                with self.assertRaises(terminal_input.MenuChanged):
                    self.act('dismiss')
                self.assertEqual(self.events, events)
                self.record_detail(outcome)
        self.clear.assert_not_called()

    def test_dismiss_refuses_other_screens(self):
        for agent, frame, version in [('claude', trust(), '2.1.337'), ('codex', center(), '0.172.0'),
                                       ('codex', signin().replace('2. Back', '2. Other'), '0.172.0')]:
            with self.subTest(agent=agent, version=version, frame=frame[:30]):
                self.target.update(agent=agent, agent_version=version)
                self.capture.return_value = frame
                self.audit.reset_mock()
                with self.assertRaisesRegex(RuntimeError, version.replace('.', r'\.')):
                    self.act('dismiss')
                self.assertEqual(self.record_detail('refused')['version'], version)
        self.choose.assert_not_called()
        self.clear.assert_not_called()


class ResumeProofTests(unittest.TestCase):
    def test_includes_claimed_shells_only_on_the_current_server(self):
        with patch.object(auto_resume, '_read', return_value={
                'server': '17:30', 'tabs': {
                    TARGET_THREAD: {'pane': '%2', 'state': 'resuming', 'claimed': True},
                    CALLER_THREAD: {'pane': '%1', 'state': 'open', 'claimed': False},
                }}):
            self.assertTrue(auto_resume.pending_for_pane('%2', '17:30'))
            self.assertFalse(auto_resume.pending_for_pane('%2', '17:31'))
            self.assertFalse(auto_resume.pending_for_pane('%1', '17:30'))


class SigninMenuTests(unittest.TestCase):
    def test_real_menu_flow_on_two_fixture_frames_with_mocked_keys(self):
        entry = {'agent': 'codex', 'id': '%2'}
        for name in ('calling-bullet.ansi', 'calling-circle.ansi'):
            with self.subTest(name=name):
                initial = signin(name)
                selected = initial.replace('\x1b[1;7m› 1.', '\x1b[0m  1.').replace(
                    '\x1b[0m  2. Back', '\x1b[1;7m› 2. Back')
                frame, keys = initial, []

                def run(args, **kwargs):
                    nonlocal frame
                    self.assertEqual(args[1:4], ['send-keys', '-t', '%2'])
                    keys.append(args[4])
                    if keys == ['Down']:
                        frame = selected
                    return subprocess.CompletedProcess(args, 0)

                menu = terminal_input.verified_numbered_menu(entry, initial, dialog='app-signin')
                self.assertIsNone(terminal_input.verified_numbered_menu(entry, initial))
                with patch.object(terminal_input, 'verify'), \
                        patch.object(terminal_input, 'capture', side_effect=lambda *a, **kw: frame):
                    terminal_input.menu_choose(entry, 2, label='Back', revision=terminal_input.menu_digest(menu),
                                               run=run, sleep=lambda _: None, dialog='app-signin')
                self.assertEqual(keys, ['Down', 'Enter'])

    def test_menu_redraw_before_cursor_move_refuses_without_keys(self):
        entry = {'agent': 'codex', 'id': '%2'}
        frame = signin()
        menu = terminal_input.verified_numbered_menu(entry, frame, dialog='app-signin')
        run = Mock()
        with patch.object(terminal_input, 'verify'), patch.object(terminal_input, 'capture',
                side_effect=(frame, frame.replace('2. Back', '2. Continue'))):
            with self.assertRaises(terminal_input.MenuChanged):
                terminal_input.menu_choose(entry, 2, label='Back', revision=terminal_input.menu_digest(menu),
                                           run=run, dialog='app-signin')
        run.assert_not_called()


class VersionTests(unittest.TestCase):
    def test_claude_version_from_the_running_binary_before_a_transcript(self):
        """A trust-stuck Claude tab has no transcript; a refusal still names its version (AGENTS.md screen rule 5)."""
        entry = {'agent': 'claude', 'owner_pid': 41}
        for exe, version in (('/srv/user/.local/share/claude/versions/2.1.337', '2.1.337'),
                             ('/usr/bin/claude', None), ('/srv/versions/not-a-version', None)):
            with self.subTest(exe=exe), patch.object(terminal_input.os, 'readlink', return_value=exe):
                self.assertEqual(terminal_input._agent_version(entry), version)
        with patch.object(terminal_input.os, 'readlink', side_effect=FileNotFoundError):
            self.assertIsNone(terminal_input._agent_version(entry))
        self.assertEqual(terminal_input._agent_version(dict(entry, agent_version='2.1.330')), '2.1.330')


class AcpCloseTests(unittest.TestCase):
    """B1477: an ACP agy tab has no terminal composer and no end-of-turn transcript record."""

    def setUp(self):
        self.target = dict(id='%9', agent='antigravity', agent_channel='acp', tmux_session='$1', thread=TARGET_THREAD)
        self.options = self.enterContext(patch.object(helper_tabs, 'read_panes', return_value={}))
        self.enterContext(patch.object(helper_tabs, 'verified_thread', return_value=TARGET_THREAD))

    def finished(self, ended, reply='Done.\nNeeds you: no', user_at=5, info=None):
        import agy_acp
        with patch.object(agy_acp, 'finished_at', return_value=ended) as host:
            result = tab_tidy._finished(self.target, info or {'state': 'Idle'}, Mock(),
                                        Mock(return_value={}), Mock(return_value={'text': reply}), Mock(return_value=user_at))
        return result, host

    def test_no_terminal_draft_is_read(self):
        draft = self.enterContext(patch.object(terminal_input, '_captured_draft', side_effect=AssertionError('screen')))
        self.assertEqual(tab_tidy._drafts(self.target, 'idle', 'frame', Mock(), Mock(return_value='web'), '1.5.30'),
                         ('', 'web'))
        draft.assert_not_called()

    def test_finished_comes_from_the_host(self):
        self.assertEqual(self.finished(10)[0], True)
        for reason, kwargs in (('no clean end', dict(ended=None)), ('prompt after the end', dict(ended=4)),
                               ('question in the reply', dict(ended=10, reply='Which one?\nNeeds you: yes')),
                               ('no reply', dict(ended=10, reply=''))):
            with self.subTest(reason=reason):
                self.assertFalse(self.finished(**kwargs)[0])

    def test_a_terminal_tab_does_not_ask_the_host(self):
        self.target = dict(self.target, agent_channel=None)
        result, host = self.finished(10)
        host.assert_not_called()
        self.assertFalse(result)  # no timeline finish in this test


class AcpLastTurnTests(unittest.TestCase):
    def test_final_reply_counts_after_a_clean_host_end(self):
        import agy_acp
        entry = {'id': '%9', 'agent': 'antigravity', 'agent_channel': 'acp', 'thread': TARGET_THREAD}
        messages = [{'role': 'user', 'text': 'Check it'}, {'role': 'assistant', 'text': 'Checked.\nNeeds you: no'}]
        with patch.object(helper_tabs, 'verified_thread', return_value=TARGET_THREAD), \
                patch.object(server, 'snapshot', return_value={'thread': TARGET_THREAD, 'messages': messages}):
            for ended, expected in ((10.0, 'Checked.\nNeeds you: no'), (None, '')):
                with self.subTest(ended=ended), patch.object(agy_acp, 'finished_at', return_value=ended):
                    self.assertEqual(server.last_turn(entry).get('text', ''), expected)


class AcpFinishedAtTests(unittest.TestCase):
    def test_only_a_clean_idle_end_counts(self):
        import agy_acp
        clean = {'state': 'idle', 'turn': None, 'pending': [],
                 'last_turn': {'token': 't', 'stop_reason': 'end_turn', 'error': None, 'ended_at': 12.5}}
        cases = (('clean', clean, 12.5), ('working', dict(clean, state='working'), None),
                 ('open turn', dict(clean, turn={'token': 'u'}), None),
                 ('pending request', dict(clean, pending=[{'request_id': 1}]), None),
                 ('cancelled', dict(clean, last_turn=dict(clean['last_turn'], stop_reason='cancelled')), None),
                 ('error', dict(clean, last_turn=dict(clean['last_turn'], error='agy stopped')), None),
                 ('older host', dict(clean, last_turn=None), None),
                 ('bad time', dict(clean, last_turn=dict(clean['last_turn'], ended_at=float('nan'))), None))
        for name, snap, expected in cases:
            with self.subTest(name=name):
                session = Mock()
                session.snapshot.return_value = snap
                pool = Mock()
                pool.connect.return_value = session
                self.assertEqual(agy_acp.finished_at({'id': '%9'}, pool=pool), expected)
        pool = Mock()
        pool.connect.return_value = None
        self.assertIsNone(agy_acp.finished_at({'id': '%9'}, pool=pool))


class AcpReviewTests(AcpCloseTests):
    def test_a_stale_done_mark_falls_back_to_the_host(self):
        self.options.return_value = {'%9': helper_tabs.PaneOptions(record=None, done=TARGET_THREAD, done_at='1')}
        self.assertTrue(self.finished(10, user_at=5)[0])   # mark older than the prompt; the host proves the end
        self.assertFalse(self.finished(None, user_at=5)[0])
        self.assertTrue(self.finished(None, user_at=0)[0])  # a valid mark still counts

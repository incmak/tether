"""B1273 stage 1: non-test Antigravity tabs on Google sign-in, --mode auto detection (B1285), and review links."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
from pathlib import Path
import shlex
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import agent_tab_cli
import agent_tabs
import agents
import antigravity
import antigravity_models
import antigravity_provider as provider
import antigravity_status
import delegate
import os
import paths
import review_links
import roles
import select
import server
import shutil
import spend_guard
import terminal_input
from test_roles import Base as RolesBase, choice

THREAD = '0f8fad5b-d9cb-469f-a165-70867728950e'
REVIEWER_THREAD = '1f8fad5b-d9cb-469f-a165-70867728950e'
FIXTURES = Path(__file__).resolve().parent / 'fixtures'
APPROVAL_120 = FIXTURES / 'antigravity_1.5.25_approval/command_120.ansi'
APPROVAL_50 = FIXTURES / 'antigravity_1.5.25_approval/command_50.ansi'
FAKE_KEY = 'fake-gemini-key-for-b1273-tests'


def agy_entry(**extra):
    return {'id': '%12', 'agent': 'antigravity', 'thread': THREAD, 'writable': True,
            'transcript': '/tmp/agy-transcript.jsonl', 'pane_name': 'Neon worker',
            'tmux_session': 'work', 'cwd': '/workspace', 'agy_mode': 'auto', **extra}


def write_jsonl(path, rows):
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')


class NeonStartAndPaidGateTests(RolesBase):
    def setUp(self):
        super().setUp()
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key = self.folder / 'gemini-api-key'
        self.choice_file = self.folder / 'antigravity_provider.json'
        self.enterContext(patch.multiple(provider, KEY_FILE=self.key, FILE=self.choice_file))
        self.enterContext(patch.object(provider, 'sandbox_status',
                                       return_value={'available': True, 'mode': 'auto', 'reason': None}))
        self.caller = {'id': '%10', 'agent': 'claude', 'thread': THREAD, 'writable': True,
                       'transcript': str(self.folder / 'caller.jsonl'), 'tmux_session': 'work'}

    def test_non_test_antigravity_start_uses_google_signin_and_auto_mode(self):
        parsed = agent_tab_cli.arguments(['start', '--agent', 'antigravity', '--model', 'gemini-4-neon-high', 'Fix bug'])
        self.assertEqual(parsed['agent'], 'antigravity')
        self.assertNotIn('test', parsed)
        parsed['session'] = self.caller['id']
        request = agent_tabs._start_request(parsed, self.caller)
        self.assertEqual((request['agent'], request['launch_role']), ('antigravity', 'new-tabs'))
        self.assertNotIn('credential', request)
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              patch.object(antigravity_models, 'models', return_value=[{'id': 'gemini-4-neon-high'}]),
              patch.object(delegate, 'new_window_after', return_value='%21'),
              patch.object(delegate, 'write_prompt', return_value=Path('/tmp/p.md'))):
            self.assertIs(delegate.validate(request, [self.caller]), self.caller)
            run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
            pane, _ = delegate.start(self.caller, request, str(self.folder), run=run)
        self.assertEqual(pane, '%21')
        typed = run.call_args_list[-2].args[0][-1]
        self.assertEqual(typed, 'agy --mode auto --model gemini-4-neon-high -i "$(cat /tmp/p.md)"')

    def test_plan_usage_gemini_key_route_applies_key_and_spend_guard(self):
        self.key.write_text(FAKE_KEY)
        self.choice_file.write_text(json.dumps({'provider': 'gemini', 'checked': True}))
        request = agent_tabs._start_request({'session': self.caller['id'], 'agent': 'antigravity', 'message': 'Fix bug'},
                                            self.caller)
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              patch.object(spend_guard, 'check') as guard):
            delegate.validate(request, [self.caller], models={'antigravity': []})
        guard.assert_called_once_with(spend_guard.GEMINI_KEY)
        # Paused spend guard blocks launch.
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              patch.object(spend_guard, 'check', side_effect=spend_guard.Paused('Gemini key daily limit reached.')),
              self.assertRaisesRegex(ValueError, 'daily limit')):
            delegate.validate(request, [self.caller], models={'antigravity': []})
        # Explicit --signin google overrides Plan-usage Gemini key to free Google sign-in.
        google_req = agent_tabs._start_request({'session': self.caller['id'], 'agent': 'antigravity',
                                                'signin': 'google', 'message': 'Fix bug'}, self.caller)
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              patch.object(spend_guard, 'check', side_effect=AssertionError('should not check paid guard'))):
            self.assertIs(delegate.validate(google_req, [self.caller]), self.caller)
            self.assertIsNone(delegate._launch_credential('antigravity', self.caller, google_req))

    def test_vertex_paid_gate_and_spend_guard_stay_enforced(self):
        # Non-test --signin vertex requires paid=True on new-tabs role.
        req = agent_tabs._start_request({'session': self.caller['id'], 'agent': 'antigravity',
                                         'signin': 'vertex', 'message': 'Task'}, self.caller)
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              patch.object(provider, 'vertex_ready', return_value=True),
              self.assertRaisesRegex(ValueError, 'paid is off for the new-tabs role')):
            delegate.validate(req, [self.caller])
        roles.set_role('new-tabs', choice('antigravity', provider.VERTEX, paid=True))
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              patch.object(provider, 'vertex_ready', return_value=True),
              patch.object(spend_guard, 'check') as guard):
            self.assertIs(delegate.validate(req, [self.caller]), self.caller)
            self.assertEqual(delegate._launch_credential('antigravity', self.caller, req), provider.VERTEX)
        self.assertEqual([c.args for c in guard.call_args_list], [(spend_guard.VERTEX,), (spend_guard.VERTEX,)])
        # Turning paid off between validate and start refuses under the send lock.
        roles.set_role('new-tabs', choice('antigravity', provider.VERTEX, paid=False))
        with self.assertRaisesRegex(ValueError, 'paid is off'):
            delegate._launch_credential('antigravity', self.caller, req)
        # --test keeps Vertex route and checks spend guard.
        test_req = agent_tabs._start_request({'session': self.caller['id'], 'agent': 'antigravity',
                                              'test': True, 'message': 'Probe'}, self.caller)
        self.assertEqual(test_req['credential'], provider.VERTEX)
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              patch.object(provider, 'vertex_ready', return_value=True),
              patch.object(spend_guard, 'check', side_effect=spend_guard.Paused('Vertex limit hit')),
              self.assertRaisesRegex(ValueError, 'Vertex limit hit')):
            delegate.validate(test_req, [self.caller])

    def test_antigravity_caller_without_agent_starts_antigravity_on_google_not_vertex(self):
        caller = agy_entry(id='%15')
        req = agent_tabs._start_request({'message': 'Follow-up task'}, caller)
        self.assertEqual((req['agent'], req['launch_role']), ('antigravity', 'new-tabs'))
        self.assertNotIn('credential', req)
        # With --reviews-me and no --agent, Auto picks Claude (another agent).
        rev = agent_tabs._start_request({'review': 'new', 'message': ''}, caller)
        self.assertEqual(rev['agent'], 'claude')


class SandboxDetectionAndModeTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(provider.paths, 'HOME', self.folder))
        self.userns = self.folder / 'unprivileged_userns_clone'
        self.apparmor = self.folder / 'apparmor_restrict_unprivileged_userns'
        self.profiles = self.folder / 'apparmor.d'
        self.profiles.mkdir()
        self.vertex_home = self.folder / 'vertex-home'
        self.agy_bin = self.folder / 'bin/agy'
        self.agy_bin.parent.mkdir(parents=True)
        self.agy_bin.write_text('#!/bin/sh\n')
        self.agy_bin.chmod(0o755)
        self.apparmor_loaded = self.folder / 'apparmor-loaded'
        self.enterContext(patch.multiple(provider, USERNS_CLONE=self.userns, APPARMOR_USERNS=self.apparmor,
                                         APPARMOR_PROFILES=self.profiles, APPARMOR_LOADED=self.apparmor_loaded,
                                         VERTEX_HOME=self.vertex_home))
        self.enterContext(patch.object(provider, 'agy_binary', return_value=str(self.agy_bin)))
        self.real_apparmor_profile_loaded = provider._apparmor_profile_loaded
        self.enterContext(patch.object(provider, '_apparmor_profile_loaded', return_value=True))
        self.enterContext(patch.object(provider.procinfo, 'DARWIN', False))
        self.enterContext(patch.object(provider.sys, 'platform', 'linux'))

    def _write_profile(self, content=None):
        text = content if content is not None else (
            f'abi <abi/4.0>,\nprofile agy {self.agy_bin} flags=(unconfined) {{\n  userns,\n}}\n'
        )
        (self.profiles / 'agy').write_text(text)

    def _write_cli_log(self, content, *, root=None):
        base = (root or self.folder) / '.gemini/antigravity-cli'
        log_dir = base / 'log'
        log_dir.mkdir(parents=True, exist_ok=True)
        target = log_dir / 'cli-20261210_142909.log'
        target.write_text(content)
        link = base / 'cli.log'
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to('log/cli-20261210_142909.log')
        return link

    def test_sysctl_userns_clone_zero_disables_auto_mode(self):
        self.userns.write_text('0\n')
        self.apparmor.write_text('0\n')
        status = provider.sandbox_status()
        self.assertEqual((status['available'], status['mode']), (False, 'default'))
        self.assertIn('unprivileged_userns_clone', status['reason'])

    def test_apparmor_restrict_without_profile_disables_auto_mode(self):
        self.userns.write_text('1\n')
        self.apparmor.write_text('1\n')
        status = provider.sandbox_status()
        self.assertEqual((status['available'], status['mode']), (False, 'default'))
        self.assertIn('AppArmor', status['reason'])

    def test_apparmor_restrict_with_active_agy_profile_enables_auto_mode(self):
        self.userns.write_text('1\n')
        self.apparmor.write_text('1\n')
        self._write_profile()
        self._write_cli_log('I1210 14:29:09 server.go:3342] Starting language server\n')
        status = provider.sandbox_status()
        self.assertEqual(status, {'available': True, 'mode': 'auto', 'reason': None})
        # Disabled profile falls back to default mode.
        (self.profiles / 'disable').mkdir()
        (self.profiles / 'disable/agy').symlink_to('../agy')
        self.assertEqual(provider.sandbox_status()['mode'], 'default')

    def test_cli_log_unavailable_overrides_profile(self):
        self.userns.write_text('1\n')
        self.apparmor.write_text('1\n')
        self._write_profile()
        self._write_cli_log(
            'W1209 13:36:46.554841 225 store.go:34] Terminal sandbox unavailable: '
            'AppArmor restricts unprivileged user namespaces\n'
        )
        status = provider.sandbox_status()
        self.assertEqual((status['available'], status['mode']), (False, 'default'))
        self.assertIn('AppArmor restricts', status['reason'])

    def test_vertex_checks_vertex_cli_log_first_then_falls_back(self):
        self.userns.write_text('1\n')
        self.apparmor.write_text('0\n')
        self._write_cli_log('I1210 clean default log\n')
        self._write_cli_log('W1210 store.go:34] Terminal sandbox unavailable: blocked in vertex\n', root=self.vertex_home)
        self.assertEqual(provider.sandbox_status()['mode'], 'auto')
        self.assertEqual(provider.sandbox_status(provider.VERTEX)['mode'], 'default')

    def test_darwin_ignores_linux_sysctls_and_respects_cli_log(self):
        self.userns.write_text('0\n')
        with patch.object(provider.procinfo, 'DARWIN', True):
            self.assertEqual(provider.sandbox_status()['mode'], 'auto')
            self._write_cli_log('W1210 store.go:34] Terminal sandbox unavailable: seatbelt disabled\n')
            self.assertEqual(provider.sandbox_status()['mode'], 'default')

    def test_apparmor_profile_parser_refuses_substring_deny_other_profile_and_unconfined_process(self):
        self.userns.write_text('1\n')
        self.apparmor.write_text('1\n')
        # Substring executable path does not match agy_binary().
        self._write_profile(f'profile other {self.agy_bin}-other {{\n  userns,\n}}\n')
        self.assertEqual(provider.sandbox_status()['mode'], 'default')
        # Explicit deny userns inside matching profile is refused.
        self._write_profile(f'profile agy {self.agy_bin} {{\n  deny userns,\n}}\n')
        self.assertEqual(provider.sandbox_status()['mode'], 'default')
        self._write_profile(f'profile agy {self.agy_bin} {{\n  audit deny userns,\n  userns,\n}}\n')
        self.assertEqual(provider.sandbox_status()['mode'], 'default')
        # userns inside another profile block does not grant it to agy.
        self._write_profile(
            f'profile other /usr/bin/other {{\n  userns,\n}}\n'
            f'profile agy {self.agy_bin} {{\n  # no userns here\n}}\n'
        )
        self.assertEqual(provider.sandbox_status()['mode'], 'default')
        # Valid profile on disk is STILL refused when no running agy process or readable kernel list confirms loading.
        self._write_profile()
        fake_proc = self.folder / 'proc'
        fake_proc.mkdir()
        with (patch.object(provider, '_apparmor_profile_loaded', side_effect=self.real_apparmor_profile_loaded),
              patch.object(provider.procinfo, 'ROOT', fake_proc),
              patch.object(provider.procinfo, 'pids', return_value=[])):
            self.assertEqual(provider.sandbox_status()['mode'], 'default')
            # Confirming via readable /sys/kernel/security/apparmor/profiles enables Auto.
            self.apparmor_loaded.write_text('agy (unconfined)\n')
            self.assertEqual(provider.sandbox_status()['mode'], 'auto')
            self.apparmor_loaded.unlink()
        # Running agy process with `unconfined` refuses Auto; `agy (unconfined)` confirms loaded profile and enables Auto.
        pid_dir = fake_proc / '4242'
        (pid_dir / 'attr/apparmor').mkdir(parents=True)
        (pid_dir / 'exe').symlink_to(self.agy_bin)
        (pid_dir / 'attr/apparmor/current').write_text('unconfined\n')
        with (patch.object(provider, '_apparmor_profile_loaded', side_effect=self.real_apparmor_profile_loaded),
              patch.object(provider.procinfo, 'ROOT', fake_proc),
              patch.object(provider.procinfo, 'pids', return_value=[4242]),
              patch.object(provider.procinfo, 'uid', return_value=os.getuid())):
            self.assertEqual(provider.sandbox_status()['mode'], 'default')
            # A loaded profile with flags=(unconfined) reports `agy (unconfined)`, NOT `unconfined`.
            (pid_dir / 'attr/apparmor/current').write_text('agy (unconfined)\n')
            self.assertEqual(provider.sandbox_status()['mode'], 'auto')

    def test_pane_mode_parses_argv_and_stops_at_double_dash(self):
        cases = (
            ([b'agy'], None),
            ([b'agy', b'--mode', b'auto'], 'auto'),
            ([b'agy', b'--mode=accept-edits'], 'accept-edits'),
            ([b'agy', b'--mode', b'plan', b'--', b'--mode', b'auto'], 'plan'),
            ([b'agy', b'--mode', b'unknown'], None),
            ([b'agy', b'--settings', b'{"agentMode":""}'], 'default'),
            ([b'agy', b'--settings={"modelProvider":"gemini","agentMode":""}'], 'default'),
            ([b'agy', b'--settings', b'{"modelProvider":"gemini"}', b'--mode', b'auto'], 'auto'),
            ([b'agy', b'--settings', b'{"agentMode":""}', b'--mode', b'auto'], 'auto'),
        )
        with patch.object(provider.procinfo, 'argv') as argv:
            for args, expected in cases:
                argv.return_value = args
                self.assertEqual(provider.pane_mode(42), expected)
            argv.side_effect = ProcessLookupError
            self.assertIsNone(provider.pane_mode(42))

    def test_antigravity_command_and_start_agent_respect_sandbox_and_existing_mode(self):
        with patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}):
            self.assertEqual(terminal_input.antigravity_command(None), 'agy --mode auto')
            self.assertTrue(terminal_input.antigravity_command(provider.VERTEX).endswith(' --mode auto'))
            entry = {'id': '%1', 'agent': 'shell'}
            run = Mock()
            with patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', '$ agy --mode auto']):
                terminal_input.start_agent(entry, 'antigravity', run=run)
            self.assertEqual(run.call_args_list[0].kwargs['input'], b'agy --mode auto')
            # Explicit --mode in arguments is not duplicated.
            run.reset_mock()
            with patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', '$ agy --mode plan']):
                terminal_input.start_agent(entry, 'antigravity', run=run, arguments=('--mode', 'plan'))
            self.assertEqual(run.call_args_list[0].kwargs['input'], b'agy --mode plan')
        with patch.object(provider, 'sandbox_status', return_value={'available': False, 'mode': 'default', 'reason': 'no'}):
            self.assertEqual(terminal_input.antigravity_command(None), 'agy --settings \'{"agentMode":""}\'')
            self.assertTrue(terminal_input.antigravity_command(provider.VERTEX).endswith(
                ' --settings \'{"agentMode":""}\''))
            self.assertTrue(terminal_input.antigravity_command(provider.GEMINI_KEY).startswith(
                'TETHER_AGY_DEFAULT_MODE=1 '))

    def test_agy_gemini_sh_merges_default_mode_into_single_settings_flag(self):
        key_file = self.folder / 'gemini-api-key'
        key_file.write_text(FAKE_KEY)
        key_file.chmod(0o600)
        fake_agy = self.folder / 'agy'
        fake_agy.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, sys\n'
            'print(json.dumps({"argv": sys.argv[1:], "env": os.environ.get("TETHER_AGY_DEFAULT_MODE")}), flush=True)\n'
        )
        fake_agy.chmod(0o700)
        source = Path(terminal_input.__file__).parent
        launch_dir = self.folder / 'launch'
        launch_dir.mkdir()
        script = shutil.copy(source / 'agy_gemini.sh', launch_dir)
        (launch_dir / 'gemini_proxy.py').symlink_to(source / 'gemini_proxy.py')
        env = dict(os.environ, PATH=f'{self.folder}:/usr/bin:/bin', TETHER_AGY_DEFAULT_MODE='1')
        with subprocess.Popen(['sh', str(script), str(key_file), '--effort', 'high'],
                              env=env, cwd=self.folder, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as proc:
            try:
                self.assertTrue(select.select([proc.stdout], [], [], 5)[0], 'Fake agy did not start.')
                stdout, stderr = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 0, stderr)
            finally:
                if proc.poll() is None:
                    proc.kill()
        result = json.loads(stdout.strip())
        self.assertEqual(result['argv'], ['--settings', '{"modelProvider":"gemini","agentMode":""}', '--effort', 'high'])
        self.assertIsNone(result['env'])

    def test_snapshot_footer_and_session_row_report_live_cycle_mode_over_launch_argv(self):
        transcript = self.folder / 'transcript.jsonl'
        write_jsonl(transcript, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nhi\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': 'hello'},
        ])
        entry = agy_entry(transcript=str(transcript), agy_mode='auto', process_start='10')
        with (patch.object(antigravity, 'CACHE', self.folder),
              patch.object(paths, 'CACHE', self.folder),
              patch.object(antigravity.procinfo, 'start_ms', return_value=0),
              patch.object(server.terminal_replies, 'capture_banner')):
            # Before any status report, explicit launch mode is reported.
            self.assertEqual(server.snapshot(entry)['mode'], 'auto')
            # Bare agy with no launch mode and no report omits mode instead of guessing default.
            bare = agy_entry(transcript=str(transcript), agy_mode=None, process_start='10')
            self.assertNotIn('mode', server.snapshot(bare))
            # Live statusline report with degraded accept-edits overrides launch argv.
            antigravity_status.capture({'conversation_id': THREAD, 'cycle_mode': 'accept-edits'})
            report_file = self.folder / 'antigravity' / f'{THREAD}.json'
            self.assertTrue(report_file.exists())
            with patch.object(antigravity, 'CACHE', self.folder / 'antigravity'):
                self.assertEqual(server.snapshot(entry)['mode'], 'accept-edits')
                # Statusline report omitting cycle_mode (Go omitempty in Default mode) overrides auto -> default.
                antigravity_status.capture({'conversation_id': THREAD, 'agent_state': 'idle'})
                self.assertEqual(server.snapshot(entry)['mode'], 'default')
                with (patch.object(server, 'cached_status', return_value=({'state': 'Idle', 'approval': None}, False)),
                      patch.object(server, 'session_context_percent', return_value=None),
                      patch.object(server, 'tab_folder', return_value='/workspace'),
                      patch.object(server, 'timeline', return_value={'since': None, 'finished': None}),
                      patch.object(server.attention.STORE, 'ask', return_value=None),
                      patch.object(server.tab_brief.STORE, 'get', return_value=None)):
                    row = server.session_row(entry)
                self.assertEqual(row['agy_mode'], 'default')
        no_transcript = agy_entry(transcript=None, agy_mode='default')
        self.assertEqual(server.snapshot(no_transcript)['mode'], 'default')

    def test_approval_card_parser_still_works_in_auto_mode(self):
        for fixture in (APPROVAL_120, APPROVAL_50):
            with self.subTest(fixture=fixture.name):
                screen = terminal_input.ANSI_SGR.sub('', fixture.read_text())
                card = terminal_input.antigravity_approval(screen)
                self.assertIsNotNone(card)
                self.assertTrue(card['actionable'])
                self.assertTrue(card['_agy_command'])
                self.assertEqual(card['answers'], {'approve': 1, 'reject': 4})
        self.assertTrue(terminal_input.AGY_MODE_HINT.search(
            'Auto mode: edits & safe commands auto-approved (shift+tab to cycle)'))


class AntigravityReviewLoopTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.links_file = self.folder / 'review-links.json'
        self.enterContext(patch.object(review_links, 'FILE', self.links_file))
        self.enterContext(patch.object(review_links, 'USED_FILE', self.folder / 'used.json'))
        self.enterContext(patch.object(review_links, '_last_sent', {}))
        self.enterContext(patch.object(review_links, '_feedback_in_flight', {}))

    def test_antigravity_review_reply_handles_pending_tools_rewrites_verdicts_and_cancel(self):
        path = self.folder / 'reviewer.jsonl'
        reviewer = agy_entry(id='%20', thread=REVIEWER_THREAD, transcript=str(path))
        req1 = f'{review_links.REQUEST_POINTER} Review id: aaaa1111. Read the full text in /tmp/req1.txt'
        req2 = f'{review_links.REQUEST_POINTER} Review id: bbbb2222. Read the full text in /tmp/req2.txt'
        # Pending while tool_calls step is latest (even with commentary text and status DONE).
        write_jsonl(path, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'content': f'<USER_REQUEST>\n{req1}\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'content': 'Reading the diff now.', 'tool_calls': [{'name': 'run_command', 'args': {}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'content': 'running'},
        ])
        self.assertIs(server.review_reply(reviewer, 'aaaa1111'), review_links.REPLY_PENDING)
        # Step 3 starts RUNNING (still pending), then rewrites step 3 out of order as DONE.
        write_jsonl(path, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'content': f'<USER_REQUEST>\n{req1}\n</USER_REQUEST>'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'RUNNING',
             'content': '1. Fix foo.py:10'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'content': 'Reading.', 'tool_calls': [{'name': 'run_command', 'args': {}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'content': 'ok'},
        ])
        self.assertIs(server.review_reply(reviewer, 'aaaa1111'), review_links.REPLY_PENDING)
        # Rewritten step 3 as DONE returns the findings.
        with path.open('a', encoding='utf-8') as out:
            out.write(json.dumps({'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                                  'content': '1. Fix foo.py:10'}) + '\n')
        self.assertEqual(server.review_reply(reviewer, 'aaaa1111'), '1. Fix foo.py:10')
        # Round 2 APPROVED preserves round 1 and returns round 2 verdict.
        commit = 'a' * 40
        with path.open('a', encoding='utf-8') as out:
            out.write(json.dumps({'step_index': 4, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                                  'content': f'<USER_REQUEST>\n{req2}\n</USER_REQUEST>'}) + '\n')
            out.write(json.dumps({'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                                  'content': f'APPROVED {commit}'}) + '\n')
        self.assertEqual(server.review_reply(reviewer, 'aaaa1111'), '1. Fix foo.py:10')
        self.assertEqual(server.review_reply(reviewer, 'bbbb2222'), f'APPROVED {commit}')
        # Interrupted turn returns REPLY_INTERRUPTED.
        req3 = f'{review_links.REQUEST_POINTER} Review id: cccc3333. Read the full text in /tmp/req3.txt'
        with path.open('a', encoding='utf-8') as out:
            out.write(json.dumps({'step_index': 6, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                                  'content': f'<USER_REQUEST>\n{req3}\n</USER_REQUEST>'}) + '\n')
            out.write(json.dumps({'step_index': 7, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'CANCELED',
                                  'content': 'partial'}) + '\n')
        self.assertIs(server.review_reply(reviewer, 'cccc3333'), review_links.REPLY_INTERRUPTED)
        # Incomplete trailing line refuses instead of returning torn data.
        with path.open('a', encoding='utf-8') as out:
            out.write('{"step_index": 8, "type": "PLANNER')
        self.assertIsNone(server.review_reply(reviewer, 'bbbb2222'))

    def test_antigravity_worker_reply_and_done_report_gate_review_requests(self):
        path = self.folder / 'worker.jsonl'
        worker = agy_entry(id='%12', thread=THREAD, transcript=str(path))
        write_jsonl(path, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nFix bug\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'content': 'Which option do you want?\nNeeds you: yes'},
        ])
        self.assertEqual(server.review_worker_reply(worker), 'Which option do you want?\nNeeds you: yes')
        self.assertFalse(review_links._done_report(worker, server.review_worker_reply, lambda _: ''))
        # When worker finishes cleanly without Needs you: yes, _done_report is True.
        write_jsonl(path, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nFix bug\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'content': 'Fixed and committed.\nNeeds you: no'},
        ])
        self.assertTrue(review_links._done_report(worker, server.review_worker_reply, lambda _: ''))

    def test_delegate_prompts_name_antigravity_and_reviewer_gets_high_effort_when_no_model(self):
        source = agy_entry(id='%12', thread=THREAD, pane_name='Neon work')
        self.assertIn('Antigravity chat', delegate.prompt_text(source, 'Task', 'claude', context=True))
        self.assertIn('Antigravity tab', delegate.reviewer_prompt(source, 'Check it', ''))
        with (patch.object(provider, 'launch', return_value=None),
              patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}),
              patch.object(delegate, 'new_window_after', return_value='%30'),
              patch.object(delegate, 'write_prompt', return_value=Path('/tmp/rev.md'))):
            run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
            delegate.start(source, {'agent': 'antigravity', 'review': 'new', 'message': ''}, str(self.folder), run=run)
            typed = run.call_args_list[-2].args[0][-1]
            self.assertEqual(typed, 'agy --mode auto --effort high -i "$(cat /tmp/rev.md)"')
            # When model is specified, --effort is NOT added (mutually exclusive on agy).
            review_links.remove('%12', '%30')
            run.reset_mock()
            with patch.object(antigravity_models, 'models', return_value=[{'id': 'gemini-4-neon-high'}]):
                delegate.start(source, {'agent': 'antigravity', 'review': 'new', 'model': 'gemini-4-neon-high',
                                        'message': ''}, str(self.folder), run=run)
            typed = run.call_args_list[-2].args[0][-1]
            self.assertEqual(typed, 'agy --mode auto --model gemini-4-neon-high -i "$(cat /tmp/rev.md)"')

    def test_end_to_end_review_loop_with_antigravity_worker_and_antigravity_reviewer(self):
        worker_log = self.folder / 'worker.jsonl'
        reviewer_log = self.folder / 'reviewer.jsonl'
        commit1 = '1' * 40
        commit2 = '2' * 40
        worker = agy_entry(id='%12', thread=THREAD, transcript=str(worker_log), pane_name='Neon worker')
        reviewer = agy_entry(id='%13', thread=REVIEWER_THREAD, transcript=str(reviewer_log), pane_name='Neon reviewer')
        write_jsonl(worker_log, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nImplement feature\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'content': 'Done and committed.'},
        ])
        write_jsonl(reviewer_log, [])
        review_links.add(worker='%12', reviewer='%13', reviewer_thread=REVIEWER_THREAD,
                         name='Neon worker', agent='antigravity', worker_thread=THREAD, seen_working=True)
        states = {'%12': 'Idle', '%13': 'Idle'}
        head = {'commit': commit1, 'dirty': False}
        sent = []

        def fake_send(entry, text, state, **kwargs):
            sent.append((entry['id'], text))
            return 'submitted'

        def step():
            review_links.observe(
                [worker, reviewer],
                lambda e: {'state': states[e['id']]},
                fake_send,
                lambda e: server.review_worker_reply(e) or '',
                review_reply=server.review_reply,
                turn_source=lambda e: ('user', time.time(), time.time()),
                turn_reply=server.review_worker_reply,
                folder=lambda e: (str(self.folder), {'path': str(self.folder / '.git'), 'dev': 1, 'ino': 1}),
                commit=lambda e: head['commit'],
                scope=lambda e: {'folder': str(self.folder), 'git_dir': {'path': str(self.folder / '.git'), 'dev': 1, 'ino': 1},
                                 'commit': head['commit'], 'dirty': head['dirty'], 'branch': 'b1273', 'files': []},
            )

        with patch.object(review_links.commit_gate, 'live_git_dir_key',
                          return_value=(str(self.folder / '.git'), 1, 1)):
            # Tick 1: worker is idle with done work -> sends review request to Antigravity reviewer.
            step()
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], '%13')
            req_id = review_links.REQUEST_PATTERN.search(sent[0][1])[1]
            # Reviewer responds with findings in its transcript.
            write_jsonl(reviewer_log, [
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'content': f'<USER_REQUEST>\n{sent[0][1]}\n</USER_REQUEST>'},
                {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'content': '1. Missing edge case in foo.py:12'},
            ])
            review_links._last_sent.clear()
            # Tick 2: reviewer is idle with findings -> forwards findings to Antigravity worker.
            step()
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[1][0], '%12')
            self.assertIn('Missing edge case in foo.py:12', sent[1][1])
            # Worker works, commits commit2, goes idle.
            states['%12'] = 'Working'
            step()
            head['commit'] = commit2
            write_jsonl(worker_log, [
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'content': '<USER_REQUEST>\nImplement feature\n</USER_REQUEST>'},
                {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'content': 'Done and committed.'},
                {'step_index': 2, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'content': f'<USER_REQUEST>\n{sent[1][1]}\n</USER_REQUEST>'},
                {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'content': 'Fixed edge case and committed.'},
            ])
            states['%12'] = 'Idle'
            review_links._last_sent.clear()
            # Tick 3: asks reviewer for round 2.
            step()
            self.assertEqual(len(sent), 3)
            self.assertEqual(sent[2][0], '%13')
            req_id2 = review_links.REQUEST_PATTERN.search(sent[2][1])[1]
            self.assertNotEqual(req_id, req_id2)
            # Reviewer approves commit2.
            with reviewer_log.open('a', encoding='utf-8') as out:
                out.write(json.dumps({'step_index': 2, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                                      'content': f'<USER_REQUEST>\n{sent[2][1]}\n</USER_REQUEST>'}) + '\n')
                out.write(json.dumps({'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                                      'content': f'APPROVED {commit2}'}) + '\n')
            review_links._last_sent.clear()
            # Tick 4: approval forwarded to Antigravity worker and recorded as approved_commit!
            step()
            self.assertEqual(len(sent), 4)
            self.assertEqual(sent[3][0], '%12')
            self.assertIn(f'APPROVED {commit2}', sent[3][1])
            self.assertEqual(review_links.approved_commits()['%12']['%13']['commit'], commit2)

    def test_vertex_tabs_cannot_join_review_links_and_review_send_checks_spend_guard(self):
        google = agy_entry(id='%12', thread=THREAD)
        vertex = agy_entry(id='%13', thread=REVIEWER_THREAD, agy_credential=provider.VERTEX)
        for pair in ({'worker': '%12', 'reviewer': '%13'}, {'worker': '%13', 'reviewer': '%12'}):
            with self.assertRaisesRegex(ValueError, 'Vertex AI test tabs cannot join review links'):
                agent_tabs.link_pair(pair, [google, vertex], lambda _: '')
        # review_send enforces spend_guard.check_entry on paid tabs (Vertex / Gemini key) before any send.
        for cred in (provider.VERTEX, provider.GEMINI_KEY):
            paid = agy_entry(id='%14', thread=REVIEWER_THREAD, agy_credential=cred)
            with (patch.object(spend_guard, 'check', side_effect=spend_guard.Paused('route paused')) as guard,
                  self.assertRaisesRegex(spend_guard.Paused, 'route paused')):
                server.review_send(paid, 'Please review')
            guard.assert_called_once_with(f'antigravity:{cred}')

    def test_corrupt_intervening_transcript_row_withholds_antigravity_review_verdict(self):
        path = self.folder / 'corrupt-reviewer.jsonl'
        reviewer = agy_entry(id='%20', thread=REVIEWER_THREAD, transcript=str(path))
        req1 = f'{review_links.REQUEST_POINTER} Review id: aaaa1111. Read the full text in /tmp/req1.txt'
        commit = 'b' * 40
        # Round 1 request, then an unreadable/corrupt round 2 request line, then round 2 APPROVED.
        # Must return None instead of skipping the corrupt line and attaching round 2's APPROVED to aaaa1111!
        path.write_text(
            json.dumps({'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                        'content': f'<USER_REQUEST>\n{req1}\n</USER_REQUEST>'}) + '\n'
            '{corrupt json line for round 2\n'
            + json.dumps({'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                          'content': f'APPROVED {commit}'}) + '\n',
            encoding='utf-8',
        )
        self.assertIsNone(server.review_reply(reviewer, 'aaaa1111'))
        # Non-dict JSON row is also refused.
        path.write_text(
            json.dumps({'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                        'content': f'<USER_REQUEST>\n{req1}\n</USER_REQUEST>'}) + '\n'
            '[1, 2, 3]\n'
            + json.dumps({'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                          'content': f'APPROVED {commit}'}) + '\n',
            encoding='utf-8',
        )
        self.assertIsNone(server.review_reply(reviewer, 'aaaa1111'))
        # Valid JSON USER_INPUT with missing content or empty <USER_REQUEST> wrapper must clear current and withhold verdict.
        for bad_user in (
            {'step_index': 1, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE'},
            {'step_index': 1, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'content': '<USER_REQUEST>\n\n</USER_REQUEST>'},
        ):
            with self.subTest(bad_user=bad_user):
                write_jsonl(path, [
                    {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                     'content': f'<USER_REQUEST>\n{req1}\n</USER_REQUEST>'},
                    bad_user,
                    {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                     'content': f'APPROVED {commit}'},
                ])
                self.assertIsNone(server.review_reply(reviewer, 'aaaa1111'))
        # Normal non-review user turn clears the active request so a later APPROVED does not attach to aaaa1111.
        write_jsonl(path, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'content': f'<USER_REQUEST>\n{req1}\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nUnrelated follow-up\n</USER_REQUEST>'},
            {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'content': f'APPROVED {commit}'},
        ])
        self.assertEqual(server.review_reply(reviewer, 'aaaa1111'), '')

    def test_delegate_refuses_vertex_participants_for_review_starts_and_session_row_exposes_credential(self):
        vertex_caller = agy_entry(id='%15', thread=THREAD, agy_credential=provider.VERTEX)
        google_caller = agy_entry(id='%16', thread=THREAD)
        # Vertex caller cannot start either --review-it ('source') or --reviews-me ('new').
        for review_mode in ('source', 'new'):
            req = {'session': vertex_caller['id'], 'thread': THREAD, 'agent': 'claude',
                   'review': review_mode, 'message': 'Check'}
            with self.subTest(caller='vertex', review=review_mode):
                with self.assertRaisesRegex(ValueError, 'Vertex AI test tabs cannot join review links'):
                    delegate.validate(req, [vertex_caller])
                with patch.object(delegate, 'new_window_after') as win:
                    with self.assertRaisesRegex(ValueError, 'Vertex AI test tabs cannot join review links'):
                        delegate.start(vertex_caller, req, str(self.folder))
                    win.assert_not_called()
        # Non-vertex caller cannot start a Vertex new tab for a review either.
        for review_mode in ('source', 'new'):
            req = {'session': google_caller['id'], 'thread': THREAD, 'agent': 'antigravity',
                   'review': review_mode, 'credential': provider.VERTEX, 'message': 'Check'}
            with (self.subTest(new='vertex', review=review_mode),
                  patch.object(provider, 'status', return_value={'agy_installed': True}),
                  patch.object(provider, 'vertex_ready', return_value=True),
                  patch.object(spend_guard, 'check')):
                with self.assertRaisesRegex(ValueError, 'Vertex AI test tabs cannot join review links'):
                    delegate.validate(req, [google_caller])
                with patch.object(delegate, 'new_window_after') as win:
                    with self.assertRaisesRegex(ValueError, 'Vertex AI test tabs cannot join review links'):
                        delegate.start(google_caller, req, str(self.folder))
                    win.assert_not_called()
        # session_row exposes agy_credential so UI hides Vertex test tabs from review linking.
        with (patch.object(server, 'cached_status', return_value=({'state': 'Idle', 'approval': None}, False)),
              patch.object(server, 'session_context_percent', return_value=None),
              patch.object(server, 'tab_folder', return_value='/workspace'),
              patch.object(server, 'timeline', return_value={'since': None, 'finished': None}),
              patch.object(server.attention.STORE, 'ask', return_value=None),
              patch.object(server.tab_brief.STORE, 'get', return_value=None)):
            self.assertEqual(server.session_row(vertex_caller).get('agy_credential'), provider.VERTEX)
            self.assertNotIn('agy_credential', server.session_row(google_caller))

    def test_review_it_records_done_base_before_send_keys_and_catches_fast_first_turn(self):
        events = []
        reviewer = agy_entry(id='%10', thread=REVIEWER_THREAD, pane_name='Reviewer')
        head_before = 'a' * 40
        head_after = 'b' * 40

        def fake_head(folder):
            events.append('head')
            return head_before if 'send' not in events else head_after

        def fake_run(argv, **kwargs):
            if 'send-keys' in argv:
                events.append('send')
            return subprocess.CompletedProcess(argv, 0, '', '')

        with (patch.object(provider, 'launch', return_value=None),
              patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}),
              patch.object(delegate, 'new_window_after', return_value='%31'),
              patch.object(delegate, 'write_prompt', return_value=Path('/tmp/work.md')),
              patch.object(delegate.review_scope, 'head', side_effect=fake_head)):
            pane, _ = delegate.start(reviewer, {'agent': 'antigravity', 'review': 'source', 'message': 'Quick fix'},
                                     str(self.folder), run=fake_run)
        self.assertEqual(pane, '%31')
        self.assertEqual(events[0], 'head')
        link = json.loads(self.links_file.read_text())[0]
        self.assertEqual(link['done_base'], head_before)
        self.assertTrue(link.get('initial_turn'))
        self.assertFalse(link.get('seen_working'))

        # Simulate worker finishing its first turn between polls (never observed Working).
        worker_log = self.folder / 'fast-worker.jsonl'
        worker = agy_entry(id='%31', thread=THREAD, transcript=str(worker_log), pane_name='Quick fix')
        sent = []

        def fake_send(entry, text, state, **kwargs):
            sent.append((entry['id'], text))
            return 'submitted'

        def step(commit_hash):
            review_links.observe(
                [worker, reviewer],
                lambda e: {'state': 'Idle'},
                fake_send,
                lambda e: server.review_worker_reply(e) or '',
                review_reply=server.review_reply,
                turn_source=lambda e: ('user', time.time(), time.time()),
                turn_reply=server.review_worker_reply,
                folder=lambda e: (str(self.folder), {'path': str(self.folder / '.git'), 'dev': 1, 'ino': 1}),
                commit=lambda e: commit_hash,
                scope=lambda e: {'folder': str(self.folder), 'git_dir': {'path': str(self.folder / '.git'), 'dev': 1, 'ino': 1},
                                 'commit': commit_hash, 'dirty': False, 'branch': 'b1273', 'files': []},
            )

        with patch.object(review_links.commit_gate, 'live_git_dir_key',
                          return_value=(str(self.folder / '.git'), 1, 1)):
            # Before any final reply exists, must NOT trigger review.
            write_jsonl(worker_log, [
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'content': '<USER_REQUEST>\nQuick fix\n</USER_REQUEST>'},
            ])
            step(head_before)
            self.assertEqual(sent, [])
            # Once the first turn completes with a final reply and new commit while Idle, review is requested!
            write_jsonl(worker_log, [
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'content': '<USER_REQUEST>\nQuick fix\n</USER_REQUEST>'},
                {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'content': 'Done and committed.'},
            ])
            step(head_after)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], '%10')
            self.assertIsNotNone(review_links.REQUEST_PATTERN.search(sent[0][1]))


if __name__ == '__main__':
    unittest.main()

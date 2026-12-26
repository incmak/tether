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
        import agy_hooks
        nonce = 'a' * 32
        hooks_dir = paths.agy_hooks() / f'pane-21-{nonce}'
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              patch.object(antigravity_models, 'models', return_value=[{'id': 'gemini-4-neon-high'}]),
              patch.object(delegate, 'new_window_after', return_value='%21'),
              patch.object(delegate, 'write_prompt', return_value=Path('/tmp/p.md')),
              patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce)):
            self.assertIs(delegate.validate(request, [self.caller]), self.caller)
            run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
            pane, _ = delegate.start(self.caller, request, str(self.folder), run=run)
        self.assertEqual(pane, '%21')
        typed = run.call_args_list[-2].args[0][-1]
        self.assertEqual(typed, f'HOME={shlex.quote(str(paths.HOME))} agy --mode auto --settings \'{{"showFeedbackSurvey":false}}\' --dangerously-skip-permissions --sandbox --add-dir {shlex.quote(str(hooks_dir))} --model gemini-4-neon-high -i "$(cat /tmp/p.md)"')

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

    def test_vertex_only_on_explicit_test_request_and_stored_roles(self):
        # Non-test --signin vertex is ALWAYS refused (roles.set_role, CLI, _start_request, and delegate),
        # even if roles.json was manually edited to store Vertex on new-tabs.
        with self.assertRaisesRegex(roles.RoleError, 'only for test tabs'):
            roles.set_role('new-tabs', choice('antigravity', provider.VERTEX, paid=True))
        stored = roles._stored()
        stored['roles']['new-tabs'] = {'agent': 'antigravity', 'signin': provider.VERTEX,
                                       'model': 'auto', 'effort': 'auto', 'paid': True}
        roles._write(stored)
        self.assertEqual(roles.read()['roles']['new-tabs']['signin'], provider.VERTEX)
        self.assertEqual(roles.pick('new-tabs', 'claude'), ('antigravity', provider.VERTEX))
        with self.assertRaisesRegex(ValueError, 'only for test tabs'):
            agent_tab_cli.arguments(['start', '--agent', 'antigravity', '--signin', 'vertex', 'Task'])
        with self.assertRaisesRegex(ValueError, 'only for test tabs'):
            agent_tabs._start_request({'session': self.caller['id'], 'agent': 'antigravity',
                                       'signin': 'vertex', 'message': 'Task'}, self.caller)
        with self.assertRaisesRegex(ValueError, 'only for test tabs'):
            delegate.validate({'session': self.caller['id'], 'thread': THREAD, 'agent': 'antigravity',
                               'signin': 'vertex', 'launch_role': 'new-tabs', 'message': 'Task'}, [self.caller])

        # Default --test --agent antigravity runs on Google sign-in (default HOME), NOT Vertex.
        test_default = agent_tabs._start_request({'session': self.caller['id'], 'agent': 'antigravity',
                                                  'test': True, 'message': 'Probe'}, self.caller)
        self.assertNotIn('credential', test_default)
        self.assertNotIn('signin', test_default)
        import agy_hooks
        nonce = 'b' * 32
        hooks_dir = paths.agy_hooks() / f'pane-22-{nonce}'
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              patch.object(delegate, 'new_window_after', return_value='%22'),
              patch.object(delegate, 'write_prompt', return_value=Path('/tmp/p.md')),
              patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce)):
            self.assertIs(delegate.validate(test_default, [self.caller]), self.caller)
            run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
            delegate.start(self.caller, test_default, str(self.folder), run=run)
        self.assertEqual(run.call_args_list[-2].args[0][-1], f'HOME={shlex.quote(str(paths.HOME))} agy --mode auto --settings \'{{"showFeedbackSurvey":false}}\' --dangerously-skip-permissions --sandbox --add-dir {shlex.quote(str(hooks_dir))} -i "$(cat /tmp/p.md)"')

        # Stored Test-role choice of Antigravity on Vertex moves to Google sign-in unless --signin vertex is explicit.
        roles.set_role('test', choice('antigravity', provider.VERTEX, paid=False))
        self.assertEqual(roles.pick('test', 'claude'), ('antigravity', 'google'))
        from_role = agent_tabs._start_request({'session': self.caller['id'], 'test': True, 'message': 'Probe'},
                                              self.caller)
        self.assertEqual((from_role['agent'], from_role['signin']), ('antigravity', 'google'))
        self.assertIsNone(delegate._launch_credential('antigravity', self.caller, from_role))

        # Explicit --test --signin vertex requires Test paid switch on, vertex_ready, and spend_guard, and uses VERTEX_HOME.
        vertex_req = agent_tabs._start_request({'session': self.caller['id'], 'agent': 'antigravity',
                                                'test': True, 'signin': 'vertex', 'message': 'Probe'}, self.caller)
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              patch.object(provider, 'vertex_ready', return_value=True),
              self.assertRaisesRegex(ValueError, 'paid is off for the test role')):
            delegate.validate(vertex_req, [self.caller])
        roles.set_role('test', choice('antigravity', provider.VERTEX, paid=True))
        # Even with Test paid=True, omitting --signin still moves to Google sign-in.
        from_paid_role = agent_tabs._start_request({'session': self.caller['id'], 'test': True, 'message': 'Probe'},
                                                   self.caller)
        self.assertEqual((from_paid_role['agent'], from_paid_role['signin']), ('antigravity', 'google'))
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              patch.object(provider, 'vertex_ready', return_value=True),
              patch.object(spend_guard, 'check') as guard,
              patch.object(delegate, 'new_window_after', return_value='%23'),
              patch.object(delegate, 'write_prompt', return_value=Path('/tmp/p.md'))):
            self.assertIs(delegate.validate(vertex_req, [self.caller]), self.caller)
            self.assertEqual(delegate._launch_credential('antigravity', self.caller, vertex_req), provider.VERTEX)
            run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
            delegate.start(self.caller, vertex_req, str(self.folder), run=run)
        self.assertEqual([c.args for c in guard.call_args_list], [(spend_guard.VERTEX,)] * 3)
        self.assertIn('agy_vertex.py', run.call_args_list[-2].args[0][-1])
        # Paused spend guard blocks explicit Vertex test launch.
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              patch.object(provider, 'vertex_ready', return_value=True),
              patch.object(spend_guard, 'check', side_effect=spend_guard.Paused('Vertex limit hit')),
              self.assertRaisesRegex(ValueError, 'Vertex limit hit')):
            delegate.validate(vertex_req, [self.caller])
        # Turning paid off between validate and start refuses under the send lock.
        roles.set_role('test', choice('antigravity', provider.VERTEX, paid=False))
        with self.assertRaisesRegex(ValueError, 'paid is off'):
            delegate._launch_credential('antigravity', self.caller, vertex_req)

    def test_reviewer_paid_gate_applies_to_resolved_plan_usage_gemini_key(self):
        self.key.write_text(FAKE_KEY)
        self.choice_file.write_text(json.dumps({'provider': 'gemini', 'checked': True}))
        token_file = paths.HOME / '.gemini/antigravity-cli/antigravity-oauth-token'
        token_file.parent.mkdir(parents=True, exist_ok=True)
        rev_req = agent_tabs._start_request({'session': self.caller['id'], 'agent': 'antigravity',
                                             'review': 'new', 'message': ''}, self.caller)
        # Paid is off for reviewers and Google sign-in is NOT ready -> refuses with a clear message.
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              self.assertRaisesRegex(ValueError, 'paid is off for reviewers.*Google sign-in is not ready')):
            delegate.validate(rev_req, [self.caller])
        with self.assertRaisesRegex(ValueError, 'paid is off for reviewers.*Google sign-in is not ready'):
            delegate._launch_credential('antigravity', self.caller, rev_req)
        # When Google sign-in IS ready -> falls back to Google sign-in (free), even if Gemini spend guard is paused!
        token_file.write_text(json.dumps({'id_token_email': 'user@example.com'}))
        self.assertTrue(provider.google_ready())
        import agy_hooks
        nonce = 'c' * 32
        hooks_dir = paths.agy_hooks() / f'pane-24-{nonce}'
        with (patch.object(provider, 'status', return_value={'agy_installed': True}),
              patch.object(antigravity_models, 'models', return_value=[{'id': 'google-only-model'}]) as models,
              patch.object(spend_guard, 'check', side_effect=AssertionError('free Google fallback must not check guard')),
              patch.object(delegate, 'new_window_after', return_value='%24'),
              patch.object(delegate, 'write_prompt', return_value=Path('/tmp/rev.md')),
              patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce)):
            model_rev = dict(rev_req, model='google-only-model')
            self.assertIs(delegate.validate(model_rev, [self.caller]), self.caller)
            self.assertIsNone(delegate._launch_credential('antigravity', self.caller, model_rev))
            run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
            delegate.start(self.caller, model_rev, str(self.folder), run=run)
        self.assertEqual(run.call_args_list[-2].args[0][-1], f'HOME={shlex.quote(str(paths.HOME))} agy --mode auto --settings \'{{"showFeedbackSurvey":false}}\' --dangerously-skip-permissions --sandbox --add-dir {shlex.quote(str(hooks_dir))} --model google-only-model -i "$(cat /tmp/rev.md)"')
        self.assertEqual([c.args for c in models.call_args_list], [(None,), (None,)])
        # Ordinary (non-reviewer) task still uses Plan-usage Gemini API key + spend guard.
        task_req = agent_tabs._start_request({'session': self.caller['id'], 'agent': 'antigravity',
                                              'message': 'Regular task'}, self.caller)
        with patch.object(spend_guard, 'check') as guard:
            self.assertEqual(delegate._launch_credential('antigravity', self.caller, task_req), provider.GEMINI_KEY)
        guard.assert_called_once_with(spend_guard.GEMINI_KEY)
        # If roles.paid_allowed allows paid for the reviewer tier, Plan-usage Gemini key is used (and spend-guarded).
        with (patch.object(roles, 'paid_allowed', return_value=True),
              patch.object(spend_guard, 'check') as guard):
            self.assertEqual(delegate._launch_credential('antigravity', self.caller, rev_req), provider.GEMINI_KEY)
        guard.assert_called_once_with(spend_guard.GEMINI_KEY)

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
        self.apparmor_policy_profiles = self.folder / 'apparmor-policy-profiles'
        self.enterContext(patch.multiple(provider, USERNS_CLONE=self.userns, APPARMOR_USERNS=self.apparmor,
                                         APPARMOR_PROFILES=self.profiles, APPARMOR_LOADED=self.apparmor_loaded,
                                         APPARMOR_POLICY_PROFILES=self.apparmor_policy_profiles,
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

    def test_apparmor_userns_matches_only_at_top_level_profile_depth_one(self):
        self.userns.write_text('1\n')
        self.apparmor.write_text('1\n')
        # Multi-line child profile granting userns does NOT grant userns to the top-level agy profile.
        self._write_profile(
            f'profile agy {self.agy_bin} flags=(unconfined) {{\n'
            f'  profile child /usr/bin/helper {{\n'
            f'    userns,\n'
            f'  }}\n'
            f'}}\n'
        )
        self.assertEqual(provider.sandbox_status()['mode'], 'default')
        # One-line child profile granting userns does NOT grant userns to the top-level agy profile.
        self._write_profile(
            f'profile agy {self.agy_bin} flags=(unconfined) {{\n'
            f'  profile child /usr/bin/helper {{ userns, }}\n'
            f'}}\n'
        )
        self.assertEqual(provider.sandbox_status()['mode'], 'default')
        # Child profile inside a non-matching outer profile whose attachment matches agy_binary is ignored.
        self._write_profile(
            f'profile outer /usr/bin/other {{\n'
            f'  profile agy {self.agy_bin} {{\n'
            f'    userns,\n'
            f'  }}\n'
            f'}}\n'
        )
        self.assertEqual(provider.sandbox_status()['mode'], 'default')
        # Quoted filenames containing commas or braces must NOT falsely match a `userns,` rule.
        self._write_profile(
            f'profile agy {self.agy_bin} flags=(unconfined) {{\n'
            f'  "/tmp/a,userns,b" r,\n'
            f'  "/tmp/a{{b}}#userns," r,\n'
            f'}}\n'
        )
        self.assertEqual(provider.sandbox_status()['mode'], 'default')
        # Unterminated `userns` without a trailing comma is not a valid top-level AppArmor rule.
        self._write_profile(f'profile agy {self.agy_bin} flags=(unconfined) {{ userns }}\n')
        self.assertEqual(provider.sandbox_status()['mode'], 'default')
        # Top-level (depth 1) userns after an include directive, glob rule, and child profile IS accepted.
        self._write_profile(
            f'profile agy {self.agy_bin} flags=(unconfined) {{\n'
            f'  include if exists <local/agy>\n'
            f'  /usr/{{lib,lib64}}/** r,\n'
            f'  profile child /usr/bin/helper {{\n'
            f'    network,\n'
            f'  }}\n'
            f'  userns,\n'
            f'}}\n'
        )
        self.assertEqual(provider.sandbox_status()['mode'], 'auto')
        # Same valid profile still keeps Default mode when kernel load cannot be confirmed.
        fake_proc = self.folder / 'proc_cold'
        fake_proc.mkdir()
        with (patch.object(provider, '_apparmor_profile_loaded', side_effect=self.real_apparmor_profile_loaded),
              patch.object(provider.procinfo, 'ROOT', fake_proc),
              patch.object(provider.procinfo, 'pids', return_value=[])):
            self.assertEqual(provider.sandbox_status()['mode'], 'default')

    def test_apparmor_policy_profiles_confirms_loaded_profile_when_flat_list_unreadable(self):
        """B1311: /sys/kernel/security/apparmor/profiles is unreadable for non-root users; after an agy self-update
        (old running agy exe becomes agy.<ns>.old (deleted)) or when no agy tab is open yet, policy/profiles/*/name
        proves the kernel loaded the profile."""
        self.userns.write_text('1\n')
        self.apparmor.write_text('1\n')
        self._write_profile()
        fake_proc = self.folder / 'proc_updated'
        old_pid = fake_proc / '5150'
        (old_pid / 'attr/apparmor').mkdir(parents=True)
        (old_pid / 'exe').symlink_to(f'{self.agy_bin}.1797300287304980732.old (deleted)')
        (old_pid / 'attr/apparmor/current').write_text('agy (unconfined)\n')
        self.apparmor_policy_profiles.mkdir()
        (self.apparmor_policy_profiles / 'bwrap.30').mkdir()
        (self.apparmor_policy_profiles / 'bwrap.30/name').write_text('bwrap\n')
        with (patch.object(provider, '_apparmor_profile_loaded', side_effect=self.real_apparmor_profile_loaded),
              patch.object(provider.procinfo, 'ROOT', fake_proc),
              patch.object(provider.procinfo, 'pids', return_value=[5150]),
              patch.object(provider.procinfo, 'uid', return_value=os.getuid())):
            # Other profiles in policy/profiles do not confirm agy.
            self.assertEqual(provider.sandbox_status()['mode'], 'default')
            # Loaded agy entry in policy/profiles confirms Auto even with no current-exe agy process.
            (self.apparmor_policy_profiles / 'agy.195').mkdir()
            (self.apparmor_policy_profiles / 'agy.195/name').write_text('agy\n')
            self.assertEqual(provider.sandbox_status()['mode'], 'auto')
        # A live running current-binary agy process that is unconfined OR under another profile refuses Auto.
        live_pid = fake_proc / '5151'
        (live_pid / 'attr/apparmor').mkdir(parents=True)
        (live_pid / 'exe').symlink_to(self.agy_bin)
        for bad_label in ('unconfined\n', 'other (enforce)\n'):
            with self.subTest(bad_label=bad_label.strip()):
                (live_pid / 'attr/apparmor/current').write_text(bad_label)
                with (patch.object(provider, '_apparmor_profile_loaded', side_effect=self.real_apparmor_profile_loaded),
                      patch.object(provider.procinfo, 'ROOT', fake_proc),
                      patch.object(provider.procinfo, 'pids', return_value=[5150, 5151]),
                      patch.object(provider.procinfo, 'uid', return_value=os.getuid())):
                    self.assertEqual(provider.sandbox_status()['mode'], 'default')
        # A stale policyfs entry (older than /etc/apparmor.d/agy) refuses Auto; once reloaded (newer), it confirms Auto.
        agy_entry = self.apparmor_policy_profiles / 'agy.195'
        profile_file = self.profiles / 'agy'
        now = profile_file.stat().st_mtime
        os.utime(agy_entry, (now - 60, now - 60))
        with (patch.object(provider, '_apparmor_profile_loaded', side_effect=self.real_apparmor_profile_loaded),
              patch.object(provider.procinfo, 'ROOT', fake_proc),
              patch.object(provider.procinfo, 'pids', return_value=[5150]),
              patch.object(provider.procinfo, 'uid', return_value=os.getuid())):
            self.assertEqual(provider.sandbox_status()['mode'], 'default')
            os.utime(agy_entry, (now + 5, now + 5))
            self.assertEqual(provider.sandbox_status()['mode'], 'auto')
            # Ride-along 1: editing the profile with preserved old mtime (cp -p / tar) still updates ctime -> refuse.
            os.utime(agy_entry, (now - 60, now - 60))
            os.utime(profile_file, (now - 120, now - 120))
            self.assertLess(profile_file.stat().st_mtime_ns, agy_entry.stat().st_mtime_ns)
            self.assertGreater(profile_file.stat().st_ctime_ns, agy_entry.stat().st_mtime_ns)
            self.assertEqual(provider.sandbox_status()['mode'], 'default')
            reloaded = max(profile_file.stat().st_mtime, profile_file.stat().st_ctime) + 5
            os.utime(agy_entry, (reloaded, reloaded))
            self.assertEqual(provider.sandbox_status()['mode'], 'auto')

    def test_apparmor_profile_matches_resolved_agy_binary_path_only(self):
        """B1311 r2 ride-along 2: the kernel attaches AppArmor profiles on the resolved exec path, not a symlink."""
        self.userns.write_text('1\n')
        self.apparmor.write_text('1\n')
        real_bin = self.folder / 'real/agy-bin'
        real_bin.parent.mkdir(parents=True)
        real_bin.write_text('#!/bin/sh\n')
        real_bin.chmod(0o755)
        link_bin = self.folder / 'bin/agy-link'
        link_bin.symlink_to(real_bin)
        with patch.object(provider, 'agy_binary', return_value=str(link_bin)):
            # Profile attaching only to the symlink path must NOT enable Auto.
            self._write_profile(f'abi <abi/4.0>,\nprofile agy {link_bin} flags=(unconfined) {{\n  userns,\n}}\n')
            self.assertEqual(provider.sandbox_status()['mode'], 'default')
            # Profile attaching to the resolved path enables Auto.
            self._write_profile(f'abi <abi/4.0>,\nprofile agy {real_bin} flags=(unconfined) {{\n  userns,\n}}\n')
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
            # B1362: the launch settings Tether writes now.
            ([b'agy', b'--settings', b'{"agentMode":"","showFeedbackSurvey":false}'], 'default'),
            ([b'agy', b'--mode', b'auto', b'--settings', b'{"showFeedbackSurvey":false}'], 'auto'),
            ([b'agy', b'--settings', b'{"showFeedbackSurvey":false}'], None),
        )
        with patch.object(provider.procinfo, 'argv') as argv:
            for args, expected in cases:
                argv.return_value = args
                self.assertEqual(provider.pane_mode(42), expected)
            argv.side_effect = ProcessLookupError
            self.assertIsNone(provider.pane_mode(42))

    def test_antigravity_command_and_start_agent_respect_sandbox_and_existing_mode(self):
        import agy_hooks
        home_prefix = f'HOME={shlex.quote(str(paths.HOME))} '
        nonce = 'd' * 32
        hooks_dir = paths.agy_hooks() / f'pane-1-{nonce}'
        add_dir = f' --add-dir {shlex.quote(str(hooks_dir))}'
        with patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}), \
                patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce):
            self.assertEqual(terminal_input.antigravity_command(None), home_prefix + 'agy --mode auto --settings \'{"showFeedbackSurvey":false}\'')
            self.assertTrue(terminal_input.antigravity_command(provider.VERTEX).endswith(' --mode auto --settings \'{"showFeedbackSurvey":false}\''))
            entry = {'id': '%1', 'agent': 'shell'}
            run = Mock()
            typed = home_prefix + 'agy --mode auto --settings \'{"showFeedbackSurvey":false}\' --dangerously-skip-permissions --sandbox' + add_dir
            with patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', '$ ' + typed]):
                terminal_input.start_agent(entry, 'antigravity', run=run)
            load_call = next(c for c in run.call_args_list if 'load-buffer' in c.args[0])
            self.assertEqual(load_call.kwargs['input'], typed.encode())
            # Explicit --mode in arguments is not duplicated; the tab still gets the survey setting (B1362).
            run.reset_mock()
            typed = home_prefix + 'agy --settings \'{"showFeedbackSurvey":false}\'' + add_dir + ' --mode plan'
            with patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', '$ ' + typed]):
                terminal_input.start_agent(entry, 'antigravity', run=run, arguments=('--mode', 'plan'))
            load_call = next(c for c in run.call_args_list if 'load-buffer' in c.args[0])
            self.assertEqual(load_call.kwargs['input'], typed.encode())
            # A user --settings (JSON or a file) is the only --settings: Tether adds no second one.
            for arguments in (('--settings', '{"agentMode":"plan"}'), ('--settings=/tmp/agy.json',)):
                run.reset_mock()
                typed = f'{home_prefix}agy{add_dir} ' + shlex.join(arguments)
                with patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', '$ ' + typed]):
                    terminal_input.start_agent(entry, 'antigravity', run=run, arguments=arguments)
                load_call = next(c for c in run.call_args_list if 'load-buffer' in c.args[0])
                self.assertEqual(load_call.kwargs['input'], typed.encode())
            agy_hooks.remove_pane('%1')
        with patch.object(provider, 'sandbox_status', return_value={'available': False, 'mode': 'default', 'reason': 'no'}):
            self.assertEqual(terminal_input.antigravity_command(None), home_prefix + 'agy --settings \'{"agentMode":"","showFeedbackSurvey":false}\'')
            self.assertTrue(terminal_input.antigravity_command(provider.VERTEX).endswith(
                ' --settings \'{"agentMode":"","showFeedbackSurvey":false}\''))
            self.assertIn(
                '--tether-settings \'{"modelProvider":"gemini","agentMode":"","showFeedbackSurvey":false}\'',
                terminal_input.antigravity_command(provider.GEMINI_KEY))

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
        self.assertEqual(result['argv'], ['--settings', '{"modelProvider":"gemini","agentMode":"","showFeedbackSurvey":false}', '--effort', 'high'])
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
                self.assertEqual(card['answers'], {'approve': None, 'reject': 4})  # the transcript adds Approve (B1382)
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

    def background_rows(self):
        text = (FIXTURES / 'antigravity_1.5.32_background_task/transcript.jsonl').read_text(encoding='utf-8')
        return {row['step_index']: row for row in map(json.loads, text.splitlines())}

    def background_reply(self, *rows):
        path = self.folder / 'background.jsonl'
        write_jsonl(path, rows)
        return server.review_reply(agy_entry(id='%20', thread=REVIEWER_THREAD, transcript=str(path)), '57cfed20')

    def test_progress_message_is_no_verdict_while_the_reviewer_waits_for_its_background_task(self):
        # B1537: the real B1533 review. Tether sent steps 106 and 113 to the worker as findings.
        rows = list(self.background_rows().values())
        states = [self.background_reply(*rows[:count]) for count in range(1, len(rows) + 1)]
        waiting, pending = review_links.REPLY_BACKGROUND, review_links.REPLY_PENDING
        self.assertEqual(states[:-1], [pending, pending, waiting, pending, pending, waiting, pending])
        self.assertEqual(states[-1], 'APPROVED 8f0355d80572416f9963a545b7f8c150fbf944f1')

    def test_only_a_verdict_passes_while_a_background_task_runs(self):
        rows = self.background_rows()
        request, started, progress, finished = (rows[step] for step in (4, 105, 106, 108))
        task = f'{REVIEWER_THREAD}/task-105'

        def reply(text, step=106):
            return {**progress, 'step_index': step, 'content': text}

        def message(sender, text):
            return {**finished, 'content': '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-17T11:43:29Z '
                                           f'sender={sender} priority=MESSAGE_PRIORITY_HIGH content={text}\n'
                                           '</SYSTEM_MESSAGE>'}

        report = '1. foo.py:3 is wrong.\nOpen finding IDs: foo\nFixed finding IDs: none\nNeeds Mak: no'
        for text in (f'APPROVED {"a" * 40}', 'DEFERRED: nothing changed.', report):
            with self.subTest(text=text):
                self.assertEqual(self.background_reply(request, started, reply(text)), text)
        findings = '1. foo.py:3 is wrong.'
        self.assertIs(self.background_reply(request, started, reply(findings)), review_links.REPLY_BACKGROUND)
        timer = {**started, 'content': started['content'].replace('Description: ', 'Description: Timer: 30s, Prompt: ')}
        killed = {**started, 'step_index': 107, 'status': 'DONE',
                  'content': f'Created At: 2026-12-17T17:13:35+05:30\nTask "{task}" cancelled.'}
        for name, start, end in (
                ('finished', started, finished),
                ('canceled', started, message(task, f'Task id "{task}" was canceled with result:')),
                ('killed', started, killed),
                ('restart', started, message('system', '[Notice] All your subagents and background tasks have been '
                                                       'stopped due to server restart.')),
                ('timer', timer, message(task, 'Check the tests.'))):
            with self.subTest(end=name):
                self.assertIs(self.background_reply(request, start, reply('Waiting.'), end), review_links.REPLY_PENDING)
                self.assertEqual(self.background_reply(request, start, end, reply(findings, 109)), findings)
        for name, end in (('another task', message(f'{REVIEWER_THREAD}/task-9',
                                                   f'Task id "{REVIEWER_THREAD}/task-9" finished with result:')),
                          ('still running', message(task, 'Background command is still running after 60s: x'))):
            with self.subTest(no_end=name):
                self.assertIs(self.background_reply(request, started, end, reply(findings, 109)),
                              review_links.REPLY_BACKGROUND)
        # A task of an earlier turn, such as a dev server, holds back no later review.
        self.assertEqual(self.background_reply({**started, 'step_index': 1}, request, reply(findings)), findings)
        earlier = {**request, 'step_index': 1, 'content': request['content'].replace('57cfed20', 'aaaa1111')}
        self.assertEqual(self.background_reply(earlier, {**started, 'step_index': 2}, request, reply(findings)),
                         findings)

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
        import agy_hooks
        nonce = 'e' * 32
        hooks_dir = paths.agy_hooks() / f'pane-30-{nonce}'
        add_dir = f' --add-dir {shlex.quote(str(hooks_dir))}'
        with (patch.object(provider, 'launch', return_value=None),
              patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}),
              patch.object(delegate, 'new_window_after', return_value='%30'),
              patch.object(delegate, 'write_prompt', return_value=Path('/tmp/rev.md')),
              patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce)):
            run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
            delegate.start(source, {'agent': 'antigravity', 'review': 'new', 'message': ''}, str(self.folder), run=run)
            typed = run.call_args_list[-2].args[0][-1]
            self.assertEqual(typed, f'HOME={shlex.quote(str(paths.HOME))} agy --mode auto --settings \'{{"showFeedbackSurvey":false}}\' --dangerously-skip-permissions --sandbox{add_dir} --effort high -i "$(cat /tmp/rev.md)"')
            # When model is specified, --effort is NOT added (mutually exclusive on agy).
            review_links.remove('%12', '%30')
            run.reset_mock()
            with patch.object(antigravity_models, 'models', return_value=[{'id': 'gemini-4-neon-high'}]):
                delegate.start(source, {'agent': 'antigravity', 'review': 'new', 'model': 'gemini-4-neon-high',
                                        'message': ''}, str(self.folder), run=run)
            typed = run.call_args_list[-2].args[0][-1]
            self.assertEqual(typed, f'HOME={shlex.quote(str(paths.HOME))} agy --mode auto --settings \'{{"showFeedbackSurvey":false}}\' --dangerously-skip-permissions --sandbox{add_dir} --model gemini-4-neon-high -i "$(cat /tmp/rev.md)"')
            agy_hooks.remove_pane('%30')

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
        # Malformed or unreadable user-boundary rows invalidate only the affected request; earlier closed requests
        # and later valid requests in the same transcript still parse normally.
        req_prev = f'{review_links.REQUEST_POINTER} Review id: 0000aaaa. Read the full text in /tmp/req0.txt'
        req_next = f'{review_links.REQUEST_POINTER} Review id: bbbb2222. Read the full text in /tmp/req2.txt'
        commit2 = 'c' * 40
        for bad_user in (
            {'step_index': 4, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE'},
            {'step_index': 4, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'content': '<USER_REQUEST>\n\n</USER_REQUEST>'},
            {'step_index': 4, 'source': 'USER_EXPLICIT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nMissing type\n</USER_REQUEST>'},
            {'step_index': 4, 'source': 'USER_EXPLICIT', 'type': 'UNKNOWN_TYPE', 'status': 'DONE',
             'content': '<USER_REQUEST>\nUnknown type\n</USER_REQUEST>'},
            {'step_index': 4, 'source': None, 'type': 'USER_INPUT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nNull source\n</USER_REQUEST>'},
            {'step_index': 4, 'source': '', 'type': 'USER_INPUT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nBlank source\n</USER_REQUEST>'},
            {'step_index': 4, 'source': 'USER_IMPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nUnrecognized source\n</USER_REQUEST>'},
        ):
            with self.subTest(bad_user=bad_user):
                write_jsonl(path, [
                    {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                     'content': f'<USER_REQUEST>\n{req_prev}\n</USER_REQUEST>'},
                    {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                     'content': '1. Earlier finding'},
                    {'step_index': 2, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                     'content': '<USER_REQUEST>\nClosed earlier turn\n</USER_REQUEST>'},
                    {'step_index': 3, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                     'content': f'<USER_REQUEST>\n{req1}\n</USER_REQUEST>'},
                    bad_user,
                    {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                     'content': f'APPROVED {commit}'},
                    {'step_index': 6, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                     'content': f'<USER_REQUEST>\n{req_next}\n</USER_REQUEST>'},
                    {'step_index': 7, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                     'content': f'APPROVED {commit2}'},
                ])
                # Earlier already-closed request stays intact.
                self.assertEqual(server.review_reply(reviewer, '0000aaaa'), '1. Earlier finding')
                # Affected active request is invalidated (not given step 5's APPROVED).
                self.assertIsNone(server.review_reply(reviewer, 'aaaa1111'))
                # Later valid request in the same transcript parses cleanly!
                self.assertEqual(server.review_reply(reviewer, 'bbbb2222'), f'APPROVED {commit2}')
        # Worker transcript also clears on malformed user boundary and parses later valid turns.
        write_jsonl(path, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nTask 1\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'content': 'Done 1.'},
            {'step_index': 2, 'source': None, 'type': 'USER_INPUT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nMalformed\n</USER_REQUEST>'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'content': 'Reply after malformed.'},
        ])
        self.assertIsNone(server.review_worker_reply(reviewer))
        with path.open('a', encoding='utf-8') as out:
            out.write(json.dumps({'step_index': 4, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                                  'content': '<USER_REQUEST>\nTask 2\n</USER_REQUEST>'}) + '\n')
            out.write(json.dumps({'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                                  'content': 'Done 2.'}) + '\n')
        self.assertEqual(server.review_worker_reply(reviewer), 'Done 2.')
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
        for review_mode, error in (('source', 'Vertex AI test tabs cannot join review links'),
                                   ('new', 'reviewer tab uses a free sign-in')):
            req = {'session': google_caller['id'], 'thread': THREAD, 'agent': 'antigravity',
                   'review': review_mode, 'signin': provider.VERTEX, 'launch_role': 'test', 'message': 'Check'}
            with (self.subTest(new='vertex', review=review_mode),
                  patch.object(roles, 'paid_allowed', return_value=True),
                  patch.object(provider, 'status', return_value={'agy_installed': True}),
                  patch.object(provider, 'vertex_ready', return_value=True),
                  patch.object(spend_guard, 'check')):
                with self.assertRaisesRegex(ValueError, error):
                    delegate.validate(req, [google_caller])
                with patch.object(delegate, 'new_window_after') as win:
                    with self.assertRaisesRegex(ValueError, error):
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

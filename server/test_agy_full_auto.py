"""Agent-started Antigravity tabs run in full auto inside agy's sandbox (Mak 2026-12-11, 1A)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import unittest
from unittest import mock

import antigravity_provider
import delegate
import terminal_input

FLAGS = ' --dangerously-skip-permissions --sandbox'
SURVEY = " --settings '{\"showFeedbackSurvey\":false}'"
AUTO = {'available': True, 'mode': 'auto', 'reason': None}
NO_SANDBOX = {'available': False, 'mode': 'default', 'reason': 'AppArmor restricts unprivileged user namespaces'}


class CommandTests(unittest.TestCase):
    def test_full_auto_adds_the_flags_only_with_a_confirmed_sandbox(self):
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=AUTO):
            self.assertTrue(terminal_input.antigravity_command(None, full_auto=True).endswith(' --mode auto' + SURVEY + FLAGS))
            self.assertNotIn('--dangerously', terminal_input.antigravity_command(None))
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=NO_SANDBOX):
            command = terminal_input.antigravity_command(None, full_auto=True)
            self.assertNotIn('--dangerously', command)
            self.assertIn('agentMode', command)

    def test_full_auto_rechecks_a_failed_sandbox_check_before_falling_back(self):
        with mock.patch.object(antigravity_provider, 'sandbox_status', side_effect=[NO_SANDBOX, AUTO]), \
                mock.patch.object(terminal_input.time, 'sleep'):
            self.assertTrue(terminal_input.antigravity_command(None, full_auto=True).endswith(' --mode auto' + SURVEY + FLAGS))
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=NO_SANDBOX) as status, \
                mock.patch.object(terminal_input.time, 'sleep'):
            self.assertNotIn('--dangerously', terminal_input.antigravity_command(None, full_auto=True))
        self.assertEqual(status.call_count, 3)

    def test_auto_mode_without_full_auto_checks_once(self):
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=NO_SANDBOX) as status:
            terminal_input.antigravity_command(None)
        self.assertEqual(status.call_count, 1)

    def test_preserve_mode_never_adds_the_flags(self):
        self.assertNotIn('--dangerously', terminal_input.antigravity_command(None, mode='preserve', full_auto=True))

    def test_gemini_key_route_keeps_the_flags_after_the_mode(self):
        with mock.patch('spend_guard.gemini_ledger', return_value='/tmp/ledger'):
            command = terminal_input.antigravity_command(antigravity_provider.GEMINI_KEY, mode='auto', full_auto=True)
        # agy_gemini.sh puts the survey setting in its own --settings, so the command adds no second one.
        self.assertTrue(command.endswith(' --mode auto' + FLAGS))
        self.assertNotIn('--settings', command)


class LaunchTests(unittest.TestCase):
    def launch(self, *, agent_started, setting):
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=AUTO), \
                mock.patch('prefs_sync.load', return_value={} if setting is None else {'agyFullAuto': setting}):
            return delegate.launch_command({'id': '%1'}, 'antigravity', '/tmp/task', 'Task', agent_started=agent_started)

    def test_agent_started_tab_uses_full_auto_by_default(self):
        self.assertIn('--mode auto' + SURVEY + FLAGS, self.launch(agent_started=True, setting=None))
        self.assertIn('--mode auto' + SURVEY + FLAGS, self.launch(agent_started=True, setting=True))

    def test_setting_off_keeps_auto_mode(self):
        command = self.launch(agent_started=True, setting=False)
        self.assertIn('--mode auto', command)
        self.assertNotIn('--dangerously', command)

    def test_user_started_tab_keeps_auto_mode(self):
        self.assertNotIn('--dangerously', self.launch(agent_started=False, setting=True))

    def test_unreadable_setting_keeps_auto_mode(self):
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=AUTO), \
                mock.patch('prefs_sync.load', side_effect=OSError('unreadable')):
            command = delegate.launch_command({'id': '%1'}, 'antigravity', '/tmp/task', 'Task', agent_started=True)
        self.assertNotIn('--dangerously', command)


if __name__ == '__main__':
    unittest.main()

"""Agent-started Antigravity tabs run in full auto inside agy's sandbox (Mak 2026-12-11, 1A)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import antigravity_provider
import delegate
import prefs_sync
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
    """The setting comes from a real prefs store (prefs_sync's file format), not a mock of load() (B1404)."""
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / 'prefs.json'
        patcher = mock.patch.object(prefs_sync, 'FILE', self.file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def launch(self, *, agent_started, setting=None):
        if setting is not None:
            prefs_sync.save({'agyFullAuto': setting})
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=AUTO):
            return delegate.launch_command({'id': '%1'}, 'antigravity', '/tmp/task', 'Task', agent_started=agent_started)

    def test_agent_started_tab_uses_full_auto_by_default(self):
        self.assertIn('--mode auto' + SURVEY + FLAGS, self.launch(agent_started=True))
        prefs_sync.save({'theme': 'dark'})  # a store without the key: unset means on
        self.assertIn('--mode auto' + SURVEY + FLAGS, self.launch(agent_started=True))
        self.assertIn('--mode auto' + SURVEY + FLAGS, self.launch(agent_started=True, setting=True))

    def test_setting_off_keeps_auto_mode(self):
        command = self.launch(agent_started=True, setting=False)
        self.assertEqual(json.loads(self.file.read_text())['prefs']['agyFullAuto'], False)
        self.assertIn('--mode auto', command)
        self.assertNotIn('--dangerously', command)

    def test_setting_off_then_on_again(self):
        self.assertNotIn('--dangerously', self.launch(agent_started=True, setting=False))
        self.assertIn(FLAGS, self.launch(agent_started=True, setting=True))

    def test_saved_value_that_is_not_true_keeps_auto_mode(self):
        """A permission bypass fails closed: a present value that is not a bool must not read as unset (B1404 r1)."""
        prefs_sync.save({'theme': 'dark'})
        for value in ('false', 'true', 0, 1, None, [], {}, 'off'):
            with self.subTest(value=value):
                data = json.loads(self.file.read_text())
                data['prefs']['agyFullAuto'] = value
                self.file.write_text(json.dumps(data))
                self.assertNotIn('agyFullAuto', prefs_sync.load()['prefs'])  # load() drops it, so the guard reads raw
                command = self.launch(agent_started=True)
                self.assertIn('--mode auto', command)
                self.assertNotIn('--dangerously', command)

    def test_user_started_tab_keeps_auto_mode(self):
        self.assertNotIn('--dangerously', self.launch(agent_started=False, setting=True))

    def test_unreadable_store_keeps_auto_mode(self):
        for text in ('{not json', '[]', '{"prefs": "x"}'):
            with self.subTest(text=text):
                self.file.write_text(text)
                self.assertNotIn('--dangerously', self.launch(agent_started=True))
        self.file.unlink()
        self.file.mkdir()  # a folder in the file's place cannot be read
        self.assertNotIn('--dangerously', self.launch(agent_started=True))


if __name__ == '__main__':
    unittest.main()

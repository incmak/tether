"""Tests for scripts/agent_screen_watch.py."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_screen_watch as mod


class FakeRunner:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        key = tuple(args)
        if key in self.responses:
            return self.responses[key]
        if args[0] in self.responses:
            return self.responses[args[0]]
        return SimpleNamespace(returncode=1, stdout='', stderr='not found')


class AgentScreenWatchTests(unittest.TestCase):
    def test_detect_versions_parses_all_three_clis(self):
        runner = FakeRunner({
            ('claude', '--version'): SimpleNamespace(returncode=0, stdout='2.1.346 (Claude Code)\n', stderr=''),
            ('codex', '--version'): SimpleNamespace(returncode=0, stdout='codex-cli 0.177.3\n', stderr=''),
            ('agy', '--version'): SimpleNamespace(returncode=0, stdout='1.5.30\n', stderr=''),
        })
        self.assertEqual(mod.detect_versions(run=runner), {
            'claude': '2.1.346', 'codex': '0.177.3', 'antigravity': '1.5.30',
        })

    def test_check_once_persists_baseline_and_emits_only_on_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / 'versions.json'
            v1 = FakeRunner({
                ('claude', '--version'): SimpleNamespace(returncode=0, stdout='2.1.346 (Claude Code)\n', stderr=''),
                ('codex', '--version'): SimpleNamespace(returncode=0, stdout='codex-cli 0.177.3\n', stderr=''),
                ('agy', '--version'): SimpleNamespace(returncode=0, stdout='1.5.30\n', stderr=''),
            })
            # First run records baseline silently.
            self.assertEqual(mod.check_once(state, run=v1), [])
            self.assertEqual(json.loads(state.read_text()), {
                'claude': '2.1.346', 'codex': '0.177.3', 'antigravity': '1.5.30',
            })
            # Repeat with same versions emits nothing.
            self.assertEqual(mod.check_once(state, run=v1), [])
            # Update Claude and Antigravity -> emits two clean lines and updates cursor.
            v2 = FakeRunner({
                ('claude', '--version'): SimpleNamespace(returncode=0, stdout='2.1.347 (Claude Code)\n', stderr=''),
                ('codex', '--version'): SimpleNamespace(returncode=0, stdout='codex-cli 0.177.3\n', stderr=''),
                ('agy', '--version'): SimpleNamespace(returncode=0, stdout='1.5.31\n', stderr=''),
            })
            self.assertEqual(mod.check_once(state, run=v2), [
                'agent-update agent=claude from=2.1.346 to=2.1.347',
                'agent-update agent=antigravity from=1.5.30 to=1.5.31',
            ])
            # Restart after update emits nothing again.
            self.assertEqual(mod.check_once(state, run=v2), [])

    def test_status_report_compares_installed_against_fixtures(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp)
            for d in ('claude_2.1.337_idle', 'codex_0.177.3_model', 'antigravity_1.5.30_acp'):
                folder = fixtures / d
                folder.mkdir()
                (folder / 'frame.txt').write_text('screen\n')
            runner = FakeRunner({
                ('claude', '--version'): SimpleNamespace(returncode=0, stdout='2.1.346 (Claude Code)\n', stderr=''),
                ('codex', '--version'): SimpleNamespace(returncode=0, stdout='codex-cli 0.177.3\n', stderr=''),
                ('agy', '--version'): SimpleNamespace(returncode=0, stdout='1.5.30\n', stderr=''),
            })
            report = mod.status_report(fixtures_dir=fixtures, run=runner)
            self.assertEqual(report['agents']['claude']['state'], 'behind')
            self.assertEqual(report['agents']['claude']['latest_fixture'], '2.1.337')
            self.assertFalse(report['agents']['claude']['has_installed_fixture'])
            self.assertEqual(report['agents']['codex']['state'], 'up_to_date')
            self.assertTrue(report['agents']['codex']['has_installed_fixture'])
            self.assertEqual(report['agents']['antigravity']['state'], 'up_to_date')

    def test_status_does_not_report_up_to_date_when_only_newer_fixture_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp)
            newer = fixtures / 'claude_2.1.347_idle'
            newer.mkdir()
            (newer / 'frame.txt').write_text('screen\n')
            runner = FakeRunner({
                ('claude', '--version'): SimpleNamespace(returncode=0, stdout='2.1.346 (Claude Code)\n', stderr=''),
                ('codex', '--version'): SimpleNamespace(returncode=1, stdout='', stderr=''),
                ('agy', '--version'): SimpleNamespace(returncode=1, stdout='', stderr=''),
            })
            report = mod.status_report(fixtures_dir=fixtures, run=runner)
            self.assertEqual(report['agents']['claude']['state'], 'missing_installed_version')
            self.assertFalse(report['agents']['claude']['has_installed_fixture'])
            self.assertEqual(report['agents']['claude']['latest_fixture'], '2.1.347')

    def test_empty_fixture_dir_does_not_count_and_prerelease_capture_matches_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp)
            # Empty directory must NOT count as coverage.
            (fixtures / 'claude_2.1.347_idle').mkdir()
            # Prerelease capture produced by capture_pane must be discovered accurately.
            cap_runner = FakeRunner({
                ('tmux', 'capture-pane', '-p', '-t', '%5'): SimpleNamespace(returncode=0, stdout='ready\n', stderr=''),
                ('tmux', 'capture-pane', '-p', '-e', '-t', '%5'): SimpleNamespace(returncode=0, stdout='ready\n', stderr=''),
            })
            mod.capture_pane('%5', agent='codex', kind='idle', version='0.177.3-alpha.2',
                             fixtures_dir=fixtures, run=cap_runner)
            ver_runner = FakeRunner({
                ('claude', '--version'): SimpleNamespace(returncode=0, stdout='2.1.347 (Claude Code)\n', stderr=''),
                ('codex', '--version'): SimpleNamespace(returncode=0, stdout='codex-cli 0.177.3-alpha.2\n', stderr=''),
                ('agy', '--version'): SimpleNamespace(returncode=1, stdout='', stderr=''),
            })
            report = mod.status_report(fixtures_dir=fixtures, run=ver_runner)
            self.assertEqual(report['agents']['claude']['state'], 'needs_fixtures')
            self.assertFalse(report['agents']['claude']['has_installed_fixture'])
            self.assertEqual(report['agents']['codex']['state'], 'up_to_date')
            self.assertTrue(report['agents']['codex']['has_installed_fixture'])
            self.assertEqual(report['agents']['codex']['latest_fixture'], '0.177.3-alpha.2')

    def test_capture_scrubs_home_username_and_extra_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp)
            fake_linux = '/' + 'home' + '/alice/apps/secret-repo'
            fake_mac = '/' + 'Users' + '/alice/apps/secret-repo'
            runner = FakeRunner({
                ('tmux', '-S', '/tmp/sock', 'capture-pane', '-p', '-t', '%9'): SimpleNamespace(
                    returncode=0, stdout=f'cwd {fake_linux}\n', stderr=''),
                ('tmux', '-S', '/tmp/sock', 'capture-pane', '-p', '-e', '-t', '%9'): SimpleNamespace(
                    returncode=0, stdout=f'\x1b[32mcwd {fake_mac}\x1b[0m\n', stderr=''),
            })
            txt, ansi = mod.capture_pane(
                '%9', agent='claude', kind='idle', name='wide', version='2.1.346',
                fixtures_dir=fixtures, socket='/tmp/sock', extra_redact=('secret-repo',), run=runner)
            self.assertEqual(txt.read_text(), 'cwd /srv/user/apps/<redacted>\n')
            self.assertEqual(ansi.read_text(), '\x1b[32mcwd /srv/user/apps/<redacted>\x1b[0m\n')

    def test_scrub_text_redacts_ansi_split_private_paths(self):
        styled = '\x1b[32m/' + 'home' + '/\x1b[1malice\x1b[0m/apps/my\x1b[33msecret\x1b[0m/file\n'
        scrubbed = mod.scrub_text(styled, home='/' + 'home' + '/alice', user='alice', extras=('mysecret',))
        plain = mod._ANSI_SEQ_RE.sub('', scrubbed)
        self.assertEqual(plain, '/srv/user/apps/<redacted>/file\n')
        self.assertNotIn('alice', scrubbed)
        self.assertNotIn('mysecret', scrubbed)

    def test_parser_modules_exist_for_all_agents(self):
        for agent in ('claude', 'codex', 'antigravity', 'all'):
            mods = mod.parser_modules(agent)
            self.assertTrue(mods, f'Expected parser modules for {agent}')


if __name__ == '__main__':
    unittest.main()

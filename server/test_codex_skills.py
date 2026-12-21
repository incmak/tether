"""Unit tests for the Codex skill-to-task index (B1549)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

import codex_skills
import paths
import project_launch


def write_skill(root, folder_name, name, description):
    skill_dir = root / folder_name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / 'SKILL.md'
    skill_file.write_text(
        f'---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n',
        encoding='utf-8',
    )
    return skill_file


class CodexSkillsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.home = self.temp / 'home'
        self.codex = self.temp / 'codex'
        self.home.mkdir()
        self.codex.mkdir()
        for attr, value in (('HOME', self.home), ('CODEX', self.codex),
                            ('TETHER', self.temp / 'tether'), ('CONFIG', self.temp / 'config')):
            patch = mock.patch.object(paths, attr, value)
            patch.start()
            self.addCleanup(patch.stop)
        for name, file in (('SYSTEM_CONFIG', 'system.toml'), ('MANAGED_CONFIG', 'managed.toml'),
                           ('MANAGED_PREFERENCES', 'managed-preferences')):
            patch = mock.patch.object(project_launch, name, self.temp / file)
            patch.start()
            self.addCleanup(patch.stop)
        env_patch = mock.patch.dict(os.environ, {'TMUX': '', 'TMUX_PANE': '', 'CODEX_HOME': '',
                                                 'TETHER_CDP_URL': '', 'TETHER_LAUNCH': ''})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_empty_when_no_skills_exist(self):
        self.assertEqual(codex_skills.collect(), [])
        self.assertEqual(codex_skills.render(), '')

    def test_collects_shared_and_codex_skills_and_skips_hidden_and_disabled(self):
        shared = self.home / '.agents' / 'skills'
        user_codex = self.codex / 'skills'
        write_skill(user_codex, 'prune-tests', 'prune-tests', 'Prune tests that guard no behavior.')
        write_skill(user_codex, '.system', 'system-hidden', 'Should be skipped because folder starts with dot.')
        kept = write_skill(shared, 'wayfinder', 'wayfinder', 'Plan a huge chunk of work as decision tickets.')
        disabled = write_skill(shared, 'frontend-design', 'frontend-design', 'Disabled in config.toml.')
        re_enabled = write_skill(shared, 'break-ui', 'break-ui', 'Stress-test a UI with worst-case data.')
        (shared / 'empty-dir').mkdir(parents=True)  # No SKILL.md

        (self.codex / 'config.toml').write_text(
            f'[[skills.config]]\npath = "{disabled}"\nenabled = false\n\n'
            f'[[skills.config]]\npath = "{re_enabled}"\nenabled = false\n\n'
            f'[[skills.config]]\npath = "{re_enabled}"\nenabled = true\n',
            encoding='utf-8',
        )

        items = dict(codex_skills.collect())
        self.assertIn('prune-tests', items)
        self.assertIn('wayfinder', items)
        self.assertIn('break-ui', items)
        self.assertNotIn('frontend-design', items)
        self.assertNotIn('system-hidden', items)
        self.assertTrue(kept.is_file())

    def test_project_local_skill_takes_precedence_over_shared(self):
        repo = self.temp / 'repo'
        (repo / '.git').mkdir(parents=True)
        write_skill(self.home / '.agents' / 'skills', 'research', 'research', 'Global research skill.')
        write_skill(repo / '.agents' / 'skills', 'research', 'research', 'Project-specific research override.')

        items = dict(codex_skills.collect(cwd=repo))
        self.assertEqual(items['research'], 'Project-specific research override.')

    def test_skips_when_omit_skill_descriptions_is_false_in_config_or_cli(self):
        write_skill(self.home / '.agents' / 'skills', 'wayfinder', 'wayfinder', 'Plan a huge chunk of work.')
        (self.codex / 'config.toml').write_text('[features]\nomit_skill_descriptions = false\n', encoding='utf-8')
        self.assertEqual(codex_skills.render(), '')
        # CLI -c override or --enable turning it back on restores injection.
        self.assertIn('`wayfinder`: Plan a huge chunk of work.',
                      codex_skills.render(cli_overrides=['features.omit_skill_descriptions=true']))
        self.assertIn('`wayfinder`: Plan a huge chunk of work.',
                      codex_skills.render(cli_args=['--enable', 'omit_skill_descriptions']))
        self.assertIn('`wayfinder`: Plan a huge chunk of work.',
                      codex_skills.render(cli_args=['--enable=omit_skill_descriptions']))
        # CLI -c or --disable turning it off suppresses injection even without config.
        (self.codex / 'config.toml').write_text('', encoding='utf-8')
        self.assertEqual(codex_skills.render(cli_overrides=['features.omit_skill_descriptions=false']), '')
        self.assertEqual(codex_skills.render(cli_args=['--disable', 'omit_skill_descriptions']), '')
        self.assertEqual(codex_skills.render(cli_args=['--disable=omit_skill_descriptions']), '')
        # Left-to-right CLI precedence: last flag wins.
        self.assertIn('`wayfinder`: Plan a huge chunk of work.',
                      codex_skills.render(cli_args=['--disable', 'omit_skill_descriptions',
                                                    '--enable', 'omit_skill_descriptions']))
        self.assertEqual(
            codex_skills.render(cli_args=['--enable', 'omit_skill_descriptions',
                                          '--disable', 'omit_skill_descriptions']),
            '',
        )

    def test_profile_features_disable_skill_index(self):
        write_skill(self.home / '.agents' / 'skills', 'wayfinder', 'wayfinder', 'Plan a huge chunk of work.')
        (self.codex / 'config.toml').write_text(
            '[profiles.verbose.features]\nomit_skill_descriptions = false\n',
            encoding='utf-8',
        )
        self.assertIn('`wayfinder`:', codex_skills.render())
        self.assertEqual(codex_skills.render(cli_args=['-p', 'verbose']), '')
        self.assertIn('`wayfinder`:',
                      codex_skills.render(cli_args=['-p', 'verbose', '--enable', 'omit_skill_descriptions']))

    def test_project_launch_respects_disable_omit_skill_descriptions_flag(self):
        write_skill(self.home / '.agents' / 'skills', 'wait-what', 'wait-what',
                    'Stop. That last message did not land: re-pitch it.')
        with mock.patch.object(project_launch, 'codex_writable', return_value=True):
            argv = project_launch.codex_args(None, ['--disable', 'omit_skill_descriptions'], cwd=self.temp)
        overrides = [arg for arg in project_launch._option(argv, '-c', '--config')
                     if arg.startswith('developer_instructions=')]
        self.assertEqual(len(overrides), 1)
        instructions = tomllib.loads('v = ' + overrides[0].split('=', 1)[1])['v']
        self.assertNotIn('## Available skills (when to use each)', instructions)

    def test_truncates_long_descriptions_at_word_boundary_and_caps_total_length(self):
        shared = self.home / '.agents' / 'skills'
        long_desc = 'word ' * 40
        for idx in range(25):
            write_skill(shared, f'skill-{idx:02d}', f'skill-{idx:02d}', long_desc)
        rendered = codex_skills.render(max_chars=700)
        self.assertLessEqual(len(rendered), 700)
        self.assertIn('more skills omitted for length.)', rendered)
        # Word-boundary truncation ends with '…' and does not split 'word'.
        self.assertIn('word…', rendered)

    def test_project_launch_injects_skill_index_before_standing_rules(self):
        write_skill(self.home / '.agents' / 'skills', 'wait-what', 'wait-what',
                    'Stop. That last message did not land: re-pitch it.')
        with mock.patch.object(project_launch, 'codex_writable', return_value=True):
            argv = project_launch.codex_args(None, [], cwd=self.temp)
        overrides = [arg for arg in project_launch._option(argv, '-c', '--config')
                     if arg.startswith('developer_instructions=')]
        self.assertEqual(len(overrides), 1)
        instructions = tomllib.loads('v = ' + overrides[0].split('=', 1)[1])['v']
        self.assertIn('## Available skills (when to use each)', instructions)
        self.assertIn('`wait-what`: Stop. That last message did not land: re-pitch it.', instructions)
        # Standing rules must remain at the end of developer_instructions.
        self.assertGreater(instructions.index('Autonomy level'), instructions.index('## Available skills'))


if __name__ == '__main__':
    unittest.main()

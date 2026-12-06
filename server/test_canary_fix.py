"""B973 fix jobs with an isolated backlog and mocked tab launches."""
import unittest_isolated  # noqa: F401
from functools import partial
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from threading import Lock
import unittest
from unittest.mock import Mock, patch

import backlog
import canary_fix
import claude_canary as canary
import codex_canary
import paths


VERSION = '2.1.336'
PROJECT = '0123456789ab'
OTHER = '0123456789ac'
NOW = 1_800_000_000
INBOX = '- [ ] Screen changed (Claude canary) #B1\n\n## repo\n- [ ] Other work #B2\n'


class CanaryFixTest(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        for key, value in dict(HOME=home, CONFIG=home / 'config', CACHE=home / 'cache',
                               TETHER=home / '.tether').items():
            self.enterContext(patch.object(paths, key, value))
        self.enterContext(patch.object(canary_fix.tether_zone.prefs_sync, 'FILE', paths.CACHE / 'prefs.json'))
        self.repo = home / 'repo'
        (self.repo / '.git').mkdir(parents=True)
        self.backlog = backlog.folder() / 'BACKLOG.md'
        self.backlog.parent.mkdir(parents=True)
        self.backlog.write_text(INBOX)
        canary._write(canary._settings(), {'enabled': True})
        canary_fix.autonomy.global_path().write_text('5\n')
        self.projects = {'%1': PROJECT, '%2': OTHER, '%3': PROJECT}
        self.run = Mock(side_effect=self.display_project)
        self.validate = self.enterContext(patch.object(canary_fix.delegate, 'validate'))
        self.launch = self.enterContext(patch.object(canary_fix.delegate, 'start', return_value=('%9', 'fix tab')))
        self.anchor = dict(id='%1', agent='claude', thread='anchor')
        self.result = self.make_result(canary.CLAUDE, VERSION, 'asks', 'refused')
        self.lock = Lock()

    def display_project(self, args, **_):
        self.assertEqual(args[:4], [paths.TMUX, 'display-message', '-p', '-t'])
        self.assertEqual(args[5:], ['#{@project}'])
        return CompletedProcess(args, 0, self.projects[args[4]] + '\n')

    def make_result(self, profile, version, group, status):
        directory = canary._store(profile) / version
        result = dict(version=version, result=status, dir=canary._home(str(directory)), issues=[],
                      changelog='not available', **{group: {'screen-120': dict(status=status, reason='Unknown row')}})
        canary._write(directory / 'result.json', result)
        return result

    def start_fix(self, name='Claude', agent='claude', version=VERSION, item='B1', directory=None, rows=None,
                  *, entries=None, now=NOW):
        return canary_fix.start(name, agent, version, item, directory or self.result['dir'], rows,
                                entries=[self.anchor] if entries is None else entries,
                                folder_of=lambda entry: entry.get('folder', self.repo),
                                run=self.run, lock=self.lock, repo=self.repo, now=now)

    def record(self, state=None, item='B1'):
        record = dict(item=item, dir=self.result['dir'])
        if state is not None:
            record['fix'] = {'state': state}
        return record

    def publish(self, *results, profile=canary.CLAUDE):
        with canary._state(profile=profile) as state:
            for result in results:
                version = result['version']
                alert = profile.alert(version, result, ['Unknown row'])
                alert['versions'] = [version]
                if result['result'] == 'refused':
                    alert['refused'] = True
                state['checked'][version] = dict(dir=result['dir'], result=result['result'], alert=alert)
            canary._publish_alerts(state, profile)
        return self.checked(profile)

    def checked(self, profile=canary.CLAUDE):
        return canary._read(canary._store(profile) / 'state.json')['checked']

    def observe(self, *entries, profile=canary.CLAUDE):
        monitor = canary.Canary(profile)
        fix = Mock(side_effect=partial(self.start_fix, entries=entries))
        spawn = Mock(side_effect=AssertionError('Unexpected canary child'))
        monitor.observe(entries, Mock(return_value=1), spawn=spawn, run=self.run,
                        clock=lambda: NOW, now=lambda: NOW, fix=fix)
        for worker in (monitor.sending, monitor.fixing):
            if worker is not None:
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
        spawn.assert_not_called()
        return fix

    def test_project_override_below_full_auto_leaves_backlog_unchanged(self):
        path = canary_fix.autonomy.project_path(PROJECT)
        path.parent.mkdir(parents=True)
        path.write_text('{"override": true, "level": 3}')
        self.assertEqual(self.start_fix(), {'state': 'skipped', 'reason': 'level 3'})
        self.assertEqual(self.backlog.read_text(), INBOX)
        self.validate.assert_not_called()
        self.launch.assert_not_called()

    def test_doing_line_or_live_item_tab_skips(self):
        doing = INBOX.replace('#B1\n', '#B1\n  - Doing: claude · pane %8\n')
        for text, entries, reason in (
            (doing, [self.anchor], 'already in progress'),
            (INBOX, [self.anchor, dict(id='%8', pane_name='B1 Manual fix')], 'already has a live tab'),
        ):
            with self.subTest(reason=reason):
                self.backlog.write_text(text)
                outcome = self.start_fix(entries=entries)
                self.assertEqual(outcome['state'], 'skipped')
                self.assertIn(reason, outcome['reason'])
                self.assertEqual(self.backlog.read_text(), text)
        self.launch.assert_not_called()

    def test_anchor_skips_a_tie_or_no_repo_tab(self):
        other = dict(id='%2', agent='codex')
        for entries, reason in (([self.anchor, other], 'tie'), ([], 'no live agent tab')):
            with self.subTest(reason=reason):
                outcome = self.start_fix(entries=entries)
                self.assertEqual(outcome['state'], 'skipped')
                self.assertIn(reason, outcome['reason'])
                self.assertEqual(self.backlog.read_text(), INBOX)
        self.launch.assert_not_called()

    def test_most_repo_tabs_win_and_started_fix_moves_item_and_writes_note(self):
        entries = [dict(id='%2', agent='codex'), self.anchor, dict(id='%3', agent='codex')]
        outcome = self.start_fix(entries=entries)
        self.assertEqual(outcome['state'], 'started')
        self.assertNotIn('error', outcome)
        self.launch.assert_called_once()
        anchor, body, repo = self.launch.call_args.args
        self.assertEqual((anchor, repo), (self.anchor, self.repo))
        self.validate.assert_called_once_with(body, entries)
        self.assertEqual(body['name'], 'B1 claude 2.1.336 fix')
        before, project = self.backlog.read_text().split('## repo\n')
        self.assertNotIn('#B1', before)
        self.assertIn('#B1\n  - Doing: claude · pane %9\n', project)
        note = Path(outcome['note'])
        self.assertIn('- screen-120: Unknown row', note.read_text())
        self.assertIn(str(note), body['message'])

    def test_failed_launch_leaves_item_in_inbox(self):
        self.launch.side_effect = RuntimeError('Launch failed')
        self.assertEqual(self.start_fix(), {'state': 'failed', 'reason': 'Launch failed'})
        self.launch.assert_called_once()
        self.assertEqual(self.backlog.read_text(), INBOX)

    def test_publish_marks_only_refused_alert_pending_and_ignores_records_without_fix(self):
        inconclusive = self.make_result(canary.CLAUDE, '2.1.337', 'asks', 'inconclusive')
        canary._save({'checked': {'2.1.335': dict(self.record(item='B2'), result='refused')}})
        checked = self.publish(self.result, inconclusive)
        self.assertEqual(checked[VERSION]['fix'], {'state': 'pending'})
        self.assertNotIn('fix', checked['2.1.337'])
        self.assertIn('item', checked['2.1.337'])
        self.observe(self.anchor).assert_called_once_with(
            'Claude', 'claude', VERSION, checked[VERSION]['item'], self.result['dir'], None, now=NOW)
        self.assertEqual(self.checked()[VERSION]['fix']['state'], 'started')
        for version in ('2.1.335', '2.1.337'):
            self.assertNotIn('fix', self.checked()[version])

    def test_two_pending_records_for_one_item_launch_once(self):
        canary._save({'checked': {VERSION: self.record('pending'), '2.1.337': self.record('pending')}})
        self.observe(self.anchor).assert_called_once()
        self.observe(self.anchor).assert_not_called()
        self.launch.assert_called_once()
        checked = self.checked()
        self.assertEqual(checked[VERSION]['fix']['state'], 'started')
        self.assertEqual(checked['2.1.337']['fix'], {'state': 'same-item', 'item': 'B1'})

    def test_starting_recovers_only_when_fix_tab_is_live(self):
        canary._save({'checked': {VERSION: self.record('starting'), '2.1.337': self.record('starting', 'B2')}})
        name = 'B1 claude 2.1.336 fix'
        self.observe(self.anchor, dict(id='%9', full_pane_name=name)).assert_not_called()
        self.launch.assert_not_called()
        checked = self.checked()
        self.assertEqual(checked[VERSION]['fix'], dict(state='started', pane='%9', name=name))
        self.assertEqual(checked['2.1.337']['fix'], {'state': 'interrupted'})

    def test_codex_profile_marks_and_launches_a_refusal(self):
        profile = codex_canary.CANARY.profile
        version = '0.172.0'
        result = self.make_result(profile, version, 'cases', 'refused')
        checked = self.publish(result, profile=profile)
        self.assertEqual(checked[version]['fix'], {'state': 'pending'})
        self.observe(self.anchor, profile=profile).assert_called_once_with(
            'Codex', 'codex', version, checked[version]['item'], result['dir'], None, now=NOW)
        outcome = self.checked(profile)[version]['fix']
        self.assertEqual(outcome['state'], 'started')
        self.assertEqual(self.launch.call_args.args[1]['name'], 'B3 codex 0.172.0 fix')
        self.assertIn('Codex 0.172.0 canary refusal', Path(outcome['note']).read_text())

    def test_note_strips_ansi_and_lists_older_fixtures_newest_first(self):
        folders = ['claude_2.1.9_ask', 'claude_2.2.0_ask', 'claude_2.1.99_ask',
                   'claude_2.1.336_ask', 'codex_0.172.0_menu']
        note = canary_fix.note('Claude', 'claude', VERSION, 'B1', 'Screen changed', 'stamp',
                               self.result, self.result['asks'], folders, {'screen.ansi': '\x1b[31mScreen\x1b[0m'})
        self.assertIn('\n```\nScreen\n```\n', note)
        self.assertNotIn('\x1b', note)
        self.assertEqual([line for line in note.splitlines() if line.endswith('/`')],
                         ['- `claude_2.1.99_ask/`', '- `claude_2.1.9_ask/`'])

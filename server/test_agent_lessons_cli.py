"""The agent CLI uses fake pane metadata and isolated lesson files."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import agent_lessons_cli as cli
import audit
import lessons
import paths

PID = 'abcdef012345'


class Cli(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('CONFIG', 'TETHER'):
            self.enterContext(patch.object(paths, name, root / name.lower()))
        (paths.TETHER / 'projects' / PID).mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, TMUX_PANE='%7', CLAUDE_CODE_SESSION_ID='', CODEX_THREAD_ID=''))
        self.enterContext(patch.object(audit, '_TABS', {}))
        self.values = {'#{@project}': PID, '#{@tether_helper}': '', '#{pane_current_command}': 'codex', '#{@chat_name}': 'Review',
                       '#{@tether_agy_launch}': ''}
        self.run = self.enterContext(patch.object(cli.subprocess, 'run', side_effect=self.process))

    def process(self, command, **options):
        # %8: a test that patches context() to another pane; the session lookup then reads that pane.
        self.assertIn(command[:5], ([paths.TMUX, 'display-message', '-p', '-t', pane] for pane in ('%7', '%8')))
        combined = command[-1] == '#{@chat_name}\t#{pane_current_command}'
        timeout = 1 if combined else 5
        self.assertEqual(options, dict(capture_output=True, text=True, timeout=timeout))
        value = '\t'.join(self.values[key] for key in command[-1].split('\t')) if combined else self.values[command[-1]]
        return SimpleNamespace(returncode=0, stdout=value)

    def invoke(self, args):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.main(args)
        return code, json.loads(output.getvalue())

    def test_propose_makes_a_candidate_and_no_lesson(self):
        import lesson_candidates
        code, result = self.invoke(['propose', '--avoid', '--quote', '3 commits had no stamp',
                                    'When a commit has no stamp, write Verified: none with the reason.'])
        self.assertEqual((code, result['status'], result['candidate']['agent'], result['candidate']['tab']),
                         (0, 'proposed', 'codex', 'Review'))
        self.assertEqual(lessons.entries(PID), [])
        self.assertEqual(len(lesson_candidates.entries(PID)), 1)
        code, result = self.invoke(['propose', '--avoid', 'When a commit has no stamp, write Verified: none with a reason.'])
        self.assertEqual((code, result['status']), (9, 'similar'))
        self.assertEqual(self.invoke(['propose', '--keep', 'Too short'])[0], 2)
        self.values['#{@tether_helper}'] = '{"owner": "%1"}'
        self.assertEqual(self.invoke(['propose', '--keep', 'When a deploy starts, read the deploy log first.'])[0], 2)

    def test_add_similar_new_reinforce_and_propose(self):
        args = ['add', '--avoid', 'When checks fail, read the exact error.']
        code, result = self.invoke(args)
        self.assertEqual((code, result['status'], result['lesson']['agent']), (0, 'added', 'codex'))
        identifier = result['lesson']['id']
        self.assertEqual(self.invoke(args)[0], 9)
        self.assertEqual(self.invoke(args[:2] + ['--new'] + args[2:])[0], 0)
        self.assertEqual(self.invoke(['reinforce', identifier])[1]['lesson']['hits'], 2)
        self.assertTrue(self.invoke(['propose-global', identifier])[1]['lesson']['proposed_global'])
        self.assertEqual(len(self.invoke(['list'])[1]['lessons']), 2)
        self.values['#{pane_current_command}'] = 'claude'
        code, result = self.invoke(['add', '--keep', '--source', 'reviewer', 'When checks pass, keep the output.'])
        self.assertEqual((code, result['lesson']['agent'], result['lesson']['source']), (0, 'claude', 'reviewer'))
        self.values['#{pane_current_command}'] = 'python'
        with patch.object(cli.sys, 'stdin', io.StringIO('When widths shrink, wrap labels.')):
            self.assertEqual(self.invoke(['add', '--keep', '-'])[1]['lesson']['agent'], '')

    def test_add_to_a_full_project_keeps_every_lesson(self):
        # B1394: 60 lessons from the person's feedback refused every add; now the add lands and nothing goes.
        for index in range(60):
            lessons.add(PID, f'When case {index} occurs, inspect the exact output.', 'avoid', 'user', 'claude', True)
        before = {row['id'] for row in lessons.entries(PID)}
        code, result = self.invoke(['add', '--avoid', 'When naming checks, use clear names.'])
        self.assertEqual((code, result['status']), (0, 'added'))
        self.assertEqual({row['id'] for row in lessons.entries(PID)}, before | {result['lesson']['id']})
        with patch.object(lessons, 'PROJECT_MAX', 61):
            code, result = self.invoke(['add', '--avoid', 'When a deploy starts, read the deploy log first.'])
        self.assertEqual(code, 2)
        self.assertIn('Tether › Project › Lessons', result['error'])
        self.assertEqual(len(lessons.entries(PID)), 61)

    def test_helper_off_no_project_and_bad_pane(self):
        self.values['#{@tether_helper}'] = '{}'
        self.assertEqual(self.invoke(['list'])[0], 2)
        self.assertFalse(lessons.path(PID).exists())
        self.values['#{@tether_helper}'] = ''
        lessons.set_enabled(False)
        self.assertEqual(self.invoke(['list']), (8, {'status': 'off'}))
        lessons.set_enabled(True)
        for pid in ('', '../x', '000000000000'):
            self.values['#{@project}'] = pid
            self.assertEqual(self.invoke(['list'])[0], 2)
        with patch.dict(os.environ, TMUX_PANE=''):
            self.assertEqual(self.invoke(['list'])[0], 2)

    def test_invalid_arguments_ids_and_tmux_errors(self):
        for args in (['remove', 'abcd1234'], ['edit', 'abcd1234'], ['add', '--avoid', 'short'],
                     ['add', '--avoid', '--source', 'agent', 'When tests fail, inspect output.'],
                     ['reinforce', 'bad'], ['reinforce', 'abcd1234'], ['add']):
            self.assertEqual(self.invoke(args)[0], 2)
        for error in (OSError('missing'), subprocess.TimeoutExpired('tmux', 5)):
            self.run.side_effect = error
            self.assertEqual(self.invoke(['list'])[0], 2)

    def test_quote_tab_pane_dispute_and_independent_reinforcement(self):
        args = ['add', '--avoid', '--quote', '-', 'When tests fail, inspect the exact error.']
        code, result = self.invoke(args)
        row = result['lesson']
        self.assertEqual((code, row['quote'], row['tab'], row['first_pane']), (0, '-', 'Review', '%7'))
        identifier = row['id']
        self.assertEqual(self.invoke(['reinforce', identifier])[1]['lesson']['status'], 'trial')
        self.assertEqual(self.invoke(['dispute', identifier, 'Tests show a different result.'])[1]['status'], 'disputed')
        self.assertEqual(self.invoke(['dispute', identifier, 'Another reason.']),
                         (2, {'error': 'This tab already disputed this lesson.'}))
        with patch.object(cli, 'context', return_value=(PID, 'codex', '%8', 'Other tab')):
            self.assertEqual(self.invoke(['reinforce', identifier])[1]['lesson']['status'], 'confirmed')
        self.assertTrue(lessons.entries(PID)[0]['disputed'])

    def test_feedback_names_the_conversation_it_came_from(self):
        # B1475: reuse is credited per conversation, so feedback carries the tab's current session.
        record = {'nonce': 'a' * 32, 'dir_dev': 1, 'dir_ino': 2, 'agents_dev': 1, 'agents_ino': 3, 'hooks_dev': 1,
                  'hooks_ino': 4, 'agy_pid': 2000, 'agy_start': '200',
                  'conversation_id': '11111111-2222-3333-4444-555555555555'}
        seen = []

        def capture(*args, **options):
            seen.append(options['session'])
            return {'id': 'abcd1234'}

        with patch.object(cli.lessons, 'reinforce', side_effect=capture), \
                patch.object(cli.lessons, 'dispute', side_effect=capture):
            with patch.dict(os.environ, CLAUDE_CODE_SESSION_ID='claude-1'):
                self.invoke(['reinforce', 'abcd1234'])
            with patch.dict(os.environ, CODEX_THREAD_ID='thread-1'):
                self.invoke(['dispute', 'abcd1234', 'Not general.'])
            self.values['#{@tether_agy_launch}'] = json.dumps(record)
            self.invoke(['reinforce', 'abcd1234'])
            self.values['#{@tether_agy_launch}'] = json.dumps(dict(record, nonce='bad'))
            self.invoke(['reinforce', 'abcd1234'])
        self.assertEqual(seen, ['claude-1', 'thread-1', record['conversation_id'], ''])

    def test_helper_refuses_every_write(self):
        self.values['#{@tether_helper}'] = 'review'
        for args in (['add', '--keep', 'When tests pass, keep the output.'], ['reinforce', 'abcd1234'],
                     ['propose-global', 'abcd1234'], ['dispute', 'abcd1234', 'Evidence differs.']):
            self.assertEqual(self.invoke(args), (2, {'error': 'Helper tabs cannot record lessons.'}))
        self.assertFalse(lessons.path(PID).exists())

    def test_missing_tab_name_falls_back_to_empty(self):
        def unnamed(command, **options):
            if command[-1] == '#{@chat_name}':
                return SimpleNamespace(returncode=1, stdout='')
            return self.process(command, **options)
        self.run.side_effect = unnamed
        row = self.invoke(['add', '--keep', 'When checks pass, keep the output.'])[1]['lesson']
        self.assertEqual(row['tab'], '')

    def test_win_shared_stats_and_global_actions(self):
        self.enterContext(patch.object(paths, 'CACHE', paths.CONFIG.parent / 'cache'))
        other = '012345abcdef'
        (paths.TETHER / 'projects' / other).mkdir(parents=True)
        k = lessons.add(other, 'When measuring parsers, use versioned real fixtures.', 'keep', 'user', 'claude')['lesson']
        lessons.keep(other, k['id'])
        lessons.promote(other, k['id'])

        code, added = self.invoke(['win', '--proof', '344 judged prompts',
                                   'Span matching raised lesson recall from 21% to 88%.'])
        self.assertEqual((code, added['status'], added['win']['agent'], added['win']['tab']),
                         (0, 'added', 'codex', 'Review'))
        self.assertEqual(self.invoke(['win', '--verified', '344 prompts',
                                      'Span matching raised lesson recall from 21% to 89%.'])[0], 9)
        with patch.object(cli.sys, 'stdin', io.StringIO('Shared pnpm store cut worktree installs to 3 MB.')):
            code, via_stdin = self.invoke(['win', '--verified', 'live probe', '-'])
            self.assertEqual((code, via_stdin['status']), (0, 'added'))
        self.assertEqual(len(self.invoke(['list'])[1]['wins']), 2)
        # Only approved global items appear in shared; unpromoted wins remain pending.
        shared = self.invoke(['shared'])[1]['items']
        self.assertEqual([item['id'] for item in shared], [k['id']])
        self.assertEqual(self.invoke(['reinforce', k['id']])[1]['lesson']['hits'], 2)
        self.assertEqual(self.invoke(['dispute', k['id'], 'Outdated rule.'])[1]['status'], 'disputed')
        self.assertEqual(self.invoke(['shared'])[1]['items'], [])
        code, stats = self.invoke(['stats', '--days', '7'])
        self.assertEqual((code, stats['days'], stats['pool']['pending_wins'], stats['pool']['disputed_shared']),
                         (0, 7, 2, 1))
        self.values['#{@tether_helper}'] = 'review'
        self.assertEqual(self.invoke(['win', '--proof', 'live check', 'Helpers cannot record verified wins.'])[0], 2)

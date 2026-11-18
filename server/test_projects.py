import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import advisor_log
import paths
import projects
import projects_api

PID = 'a1b2c3d4e5f6'


class Run:
    """A fake tmux: one session $3 named 'web', with or without @project."""

    def __init__(self, project=''):
        self.project = project
        self.calls = []

    def __call__(self, args, **_):
        self.calls.append(args)
        if args[1] == 'display-message':
            target = args[4]
            if target != '$3:':
                return SimpleNamespace(returncode=1, stdout='', stderr="can't find session")
            return SimpleNamespace(returncode=0, stdout=f'$3\tweb\t{self.project}\n', stderr='')
        if args[1] == 'set-option':
            self.project = args[-1]
            return SimpleNamespace(returncode=0, stdout='', stderr='')
        raise AssertionError(args)


class Handler:
    def __init__(self, path, body=None):
        self.path = path
        raw = json.dumps(body).encode() if body is not None else b''
        self.headers = {'Content-Length': str(len(raw))}
        self.rfile = io.BytesIO(raw)
        self.status = self.body = None

    def respond(self, status, body):
        self.status, self.body = status, body


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / 'home'
        self.home.mkdir()
        patch = mock.patch.object(paths, 'TETHER', Path(temp.name) / 'tether')
        patch.start()
        self.addCleanup(patch.stop)

    def test_session_gets_an_id_once(self):
        run = Run()
        pid, name = projects.session_project('$3', run)
        self.assertRegex(pid, projects.ID)
        self.assertEqual(name, 'web')
        self.assertEqual(projects.session_project('$3', run)[0], pid)
        self.assertEqual(sum(call[1] == 'set-option' for call in run.calls), 1)

    def test_bad_session_and_bad_id(self):
        with self.assertRaises(projects.ProjectError):
            projects.session_project('web; rm', Run())
        with self.assertRaises(projects.ProjectError) as gone:
            projects.session_project('$9', Run())
        self.assertEqual(gone.exception.status, 404)
        for bad in ('../x', 'A1B2C3D4E5F6', '', None, 'a1b2c3d4e5f6/..'):
            with self.assertRaises(projects.ProjectError):
                projects.bundle(bad)

    def test_empty_project_injects_agent_guidance_and_writes_no_folder(self):
        text = projects.render(PID)
        self.assertIn('## Notes', text)
        self.assertIn(str(projects.bundle(PID) / 'notes'), text)
        self.assertNotIn('## Instructions', text)
        self.assertIn('@chat_icon', text)  # agents learn to set their tab icon
        # Count the notes and code paths at a typical install length, not the test or CI folder length.
        code = str(Path(projects.__file__).resolve().parent.parent)
        real = text.replace(str(projects.bundle(PID)), f'/srv/user/.tether/projects/{PID}')
        real = real.replace(code, '/srv/user/apps/tether')
        real = real.replace(sys.executable, '/usr/bin/python3')  # CI's interpreter path is about 36 characters longer
        self.assertLess(len(real), 3770)  # +150 subagents-first rule, +150 worker tab for a separate task (2026-11-14), +100 close --self (2026-11-15), +220 watchers use Monitor (2026-11-17), +145 reminders CLI (2026-11-18)
        self.assertIn('use Monitor', text)
        self.assertLess(text.index('## Claims of absence'), text.index('## Watchers'))
        self.assertLess(text.index('## Watchers'), text.index('## New tabs and reviewers'))
        self.assertIn('not evidence of absence', text)
        self.assertLess(text.index('## Naming tabs'), text.index('## Claims of absence'))
        self.assertLess(text.index('## Claims of absence'), text.index('## New tabs and reviewers'))
        self.assertLess(text.index('## Tab icon'), text.index('## New tabs and reviewers'))
        self.assertLess(text.index('## Tab icon'), text.index('## Naming tabs'))
        self.assertLess(text.index('## Naming tabs'), text.index('## New tabs and reviewers'))
        self.assertLess(text.index('## Notes'), text.index('## Tab icon'))
        self.assertIn('Use your own subagents', text[text.index('## New tabs and reviewers'):text.index('## Backlog')])
        self.assertIn(str(Path(projects.__file__).with_name('agent_tab_cli.py')), text)
        for option in ('--review-it', '--reviews-me', '--agent claude|codex', '--name NAME',
                       '--cwd DIR', '--worktree BRANCH', '--context', 'stop --worker %N [--reviewer %N]', '`list`',
                       '`escalate --pane %N` sends a helper tab\'s paused review to Mak.',
                       '`link --worker %N --reviewer %N` makes one open tab review another.', 'Start your review reply with APPROVED when nothing is wrong.',
                       'send --pane %N "text"', 'wait --pane %N [--timeout SECONDS]',
                       'max 600', '3 timeout (still working)', '4 gone', '5 needs_input (with prompt), 6 no_turn (none in 60 s; message may be lost).'):
            self.assertIn(option, text)
        self.assertIn(
            'not raw tmux. Options: `--review-it` '
            '(this tab reviews each turn of the new tab), '
            '`--reviews-me` (the new tab reviews this tab), ', text)
        self.assertIn("`--stack GOAL` (1–3 words; names the new tab. It opens in this tab's stack, or in none; `--stack Unstacked` = none)", text)
        self.assertIn(
            'Start your review reply with APPROVED when nothing is wrong. '
            '`send --pane %N "text"` (`-` = stdin) steers a tab you started. '
            '`wait --pane %N [--timeout SECONDS]` (max 600) prints its new reply as JSON. '
            'Exit: 0 finished, 3 timeout (still working), 4 gone, 5 needs_input (with prompt), 6 no_turn (none in 60 s; message may be lost). '
            'When a tab you started or review is done, save a note in notes/ (what it did, outcome, findings), '
            'then run `close --pane %N`. Busy tabs stay open.', text)
        self.assertIn('Asked to close this tab: run `close --self`', text)
        self.assertFalse(projects.has_context(PID, self.home))
        state = projects.state(PID, self.home)
        self.assertEqual((state['chars'] > 0, state['revision']), (True, 0))
        projects.set_name(PID, 'web')
        projects.mark_seen(PID)
        self.assertFalse(projects.bundle(PID).exists())

    def test_instructions_count_revisions_and_refuse_a_stale_save(self):
        projects.set_instructions(PID, 'Use pnpm.', 0)
        self.assertEqual(projects.meta(PID)['revision'], 1)
        with self.assertRaises(projects.ProjectError) as stale:
            projects.set_instructions(PID, 'Use npm.', 0)
        self.assertEqual(stale.exception.status, 409)
        self.assertEqual(projects.instructions(PID), 'Use pnpm.\n')
        text = projects.render(PID)
        self.assertIn('## Instructions\nUse pnpm.', text)
        self.assertIn('Project guidance from Tether', text)

    def test_render_stays_inside_the_budget(self):
        projects.set_instructions(PID, 'x' * 20000, 0)
        projects.set_name(PID, 'web')
        text = projects.render(PID)
        self.assertTrue(text.startswith('# Tether project: web\n'))
        self.assertIn(f'Project folder: {projects.bundle(PID)}\n', text)
        self.assertIn('\n## Notes\n', text)
        self.assertLessEqual(len(text), projects.BUDGET)
        projects.set_budget(PID, 10000, 1)
        text = projects.render(PID)
        self.assertLessEqual(len(text), 10000)
        self.assertIn('Cut to fit', text)
        with self.assertRaises(projects.ProjectError):
            projects.set_budget(PID, 50000, 2)

    def test_pins_link_and_copy_and_refuse_secrets(self):
        (self.home / 'docs').mkdir()
        (self.home / 'docs/spec.md').write_text('spec')
        (self.home / '.env').write_text('TOKEN=1')
        projects.pin(PID, '~/docs/spec.md', 'link', 0, self.home)
        projects.pin(PID, '~/docs/spec.md', 'copy', 1, self.home)
        with self.assertRaises(projects.ProjectError):
            projects.pin(PID, '~/docs/spec.md', 'link', 2, self.home)
        with self.assertRaises(projects.ProjectError) as secret:
            projects.pin(PID, '~/.env', 'copy', 2, self.home)
        self.assertEqual(secret.exception.status, 403)
        with self.assertRaises(projects.ProjectError):
            projects.pin(PID, '/etc/passwd', 'link', 2, self.home)
        found = projects.pins(PID, self.home)
        self.assertEqual([(item['kind'], item['name']) for item in found], [('copy', 'spec 2.md'), ('link', 'spec.md')])
        self.assertIn('- spec.md: ~/docs/spec.md', projects.render(PID, home=self.home))
        (self.home / 'docs/spec.md').unlink()
        self.assertTrue(projects.pins(PID, self.home)[1]['missing'])
        projects.unpin(PID, 'spec.md', 2)
        projects.unpin(PID, 'spec 2.md', 3)
        self.assertEqual(projects.pins(PID, self.home), [])
        with self.assertRaises(projects.ProjectError):
            projects.unpin(PID, '../project.json', 4)

    def test_context_tree_orders_guidance_and_notes(self):
        area = {'pid': 'b1b2c3d4e5f6', 'name': 'Work'}
        stack = {'pid': 'c1b2c3d4e5f6', 'name': 'Docs'}
        projects.set_budget(PID, projects.BUDGET_MAX, 0)
        projects.set_instructions(PID, 'Session rule.', 1)
        projects.set_instructions(stack['pid'], 'Stack rule.', 0)
        without = projects.render(PID, home=self.home, group=stack)
        self.assertEqual(projects.render(PID, home=self.home, group=stack, area=area), without)
        projects.set_instructions(area['pid'], 'Group rule.', 0)
        for pid, name in ((area['pid'], 'group'), (PID, 'session'), (stack['pid'], 'stack')):
            (self.home / f'{name}.txt').write_text(name)
            projects.pin(pid, f'~/{name}.txt', 'link', projects.meta(pid)['revision'], self.home)
            projects.write_note(pid, f'{name}.md', f'# A {name} note\nA {name} fact.')
        text = projects.render(PID, home=self.home, group=stack, area=area)
        expected = ['# Tether project', '## Notes', '## Group: Work', 'Every session in this group',
                    'Group folder:', 'Save group notes', 'Group rule.', 'group.txt', 'Session rule.',
                    'session.txt', '## Stack: Docs', 'Save stack notes', 'Stack rule.', 'stack.txt',
                    '## Tab icon', '### Group notes',
                    '### Project notes', '### Stack notes', 'A group fact.', 'A session fact.', 'A stack fact.']
        offsets = [text.index(part) for part in expected]
        self.assertEqual(offsets, sorted(offsets))
        self.assertEqual(text.count('When these parts conflict, the closest one wins: stack, then session, then group.'), 1)
        projects.set_budget(PID, projects.BUDGET_MIN, projects.meta(PID)['revision'])
        text = projects.render(PID, home=self.home, group=stack, area=area)
        for rule in ('Group rule.', 'Session rule.', 'Stack rule.'):
            self.assertIn(rule, text)

    def test_groupless_render_matches_the_pre_area_fixtures(self):
        projects.set_budget(PID, projects.BUDGET_MAX, 0)

        def digest():
            text = projects.render(PID, home=self.home)
            for path, label in ((paths.TETHER, '<TETHER>'), (Path(projects.__file__).resolve().parent, '<SERVER>'),
                                (sys.executable, '<PYTHON>')):
                text = text.replace(str(path), label)
            return hashlib.sha256(text.encode()).hexdigest()

        # Pre-area output on f1623e1 with install paths replaced above.
        self.assertEqual(digest(), 'bc629ba93837264673c62bb03ddb86ba6d5dcc60fb2c2f5807b9c27bbea22457')
        (self.home / 'spec.md').write_text('spec')
        projects.set_instructions(PID, 'Use pnpm.', 1)
        projects.pin(PID, '~/spec.md', 'copy', 2, self.home)
        projects.write_note(PID, 'setup.md', '# Setup\nRun make.')
        projects.set_name(PID, 'Web')
        self.assertEqual(digest(), '440dfce614a56552212a5773c5a4c9cdaef6db829fdff266e9e67ce3dfe244a3')

    def test_oversized_guidance_cannot_evict_another_level(self):
        area = {'pid': 'b1b2c3d4e5f6', 'name': 'Work'}
        stack = {'pid': 'c1b2c3d4e5f6', 'name': 'Docs'}
        for pid in (PID, area['pid'], stack['pid']):
            projects.set_instructions(pid, 'Long instruction. ' * 1000, 0)
        projects.set_name(PID, 'Web')
        for budget in (projects.BUDGET, projects.BUDGET_MIN):
            with self.subTest(budget=budget):
                projects.set_budget(PID, budget, projects.meta(PID)['revision'])
                text = projects.render(PID, home=self.home, group=stack, area=area)
                self.assertLessEqual(len(text), budget)
                for title, name, pid in (('# Tether project: Web', 'Project', PID),
                                         ('## Group: Work', 'Group', area['pid']),
                                         ('## Stack: Docs', 'Stack', stack['pid'])):
                    self.assertIn(title, text)
                    self.assertIn(f'{name} folder: {projects.bundle(pid)}\n', text)
                    self.assertIn(f'Full text is in the {name.lower()} folder.', text)
                for level, pid in (('group', area['pid']), ('stack', stack['pid'])):
                    self.assertIn(f'Save {level} notes in {projects.bundle(pid)}/notes/', text)

    def test_notes_list_new_badge_and_soft_delete(self):
        projects.write_note(PID, 'MEMORY.md', '- [Build](build.md)\n')
        projects.write_note(PID, 'build.md', '---\nname: build\ndescription: How to build\n---\nRun make.\n')
        names = {item['name']: item for item in projects.notes(PID)}
        self.assertEqual(names['build.md']['title'], 'build')
        self.assertTrue(names['build.md']['new'])
        projects.mark_seen(PID)
        self.assertFalse(any(item['new'] for item in projects.notes(PID)))
        # Note excerpts come last. Give them space independent of the launch command path lengths.
        projects.set_budget(PID, projects.BUDGET_MAX, 0)
        claude, codex = projects.render(PID, 'claude'), projects.render(PID, 'codex')
        self.assertEqual(claude, codex)
        self.assertIn('### MEMORY.md', claude)
        self.assertIn('Run make.', claude)
        self.assertIn('Keep your own memory as before.', claude)
        projects.delete_note(PID, 'build.md')
        self.assertEqual([item['name'] for item in projects.notes(PID)], ['MEMORY.md'])
        self.assertEqual(len(list((projects.bundle(PID) / 'notes/.trash').iterdir())), 1)
        for bad in ('../x.md', 'a/b.md', 'x.txt', '.hidden.md'):
            with self.assertRaises(projects.ProjectError):
                projects.write_note(PID, bad, 'x')

    def test_only_five_newest_notes_have_text(self):
        # Test the excerpt count separately from truncation by the launch budget.
        projects.set_budget(PID, projects.BUDGET_MAX, 0)
        for at in range(7):
            projects.write_note(PID, f'n{at}.md', f'# Note {at}\nbody {at}\n')
            os.utime(projects.bundle(PID) / f'notes/n{at}.md', (time.time() + at, time.time() + at))
        text = projects.render(PID, 'codex')
        self.assertEqual(text.count('\n### n'), 5)  # five excerpts; the list has its own '### Project notes' heading
        self.assertIn('- n0.md: Note 0', text)
        self.assertNotIn('body 0', text)

    def test_archive_moves_the_bundle(self):
        projects.set_instructions(PID, 'x', 0)
        projects.archive(PID)
        self.assertFalse(projects.bundle(PID).exists())
        self.assertEqual(len(list((projects.root() / '.archive').iterdir())), 1)

    def test_marks_show_context_and_stale_panes(self):
        other = 'b1b2c3d4e5f6'
        projects.set_instructions(PID, 'Use pnpm.', 0)
        lines = (f'$3\t{PID}\t%1\t{PID}:1\n$3\t{PID}\t%2\t{PID}:0\n$3\t{PID}\t%3\t\n'
                 f'$3\t{PID}\t%4\t{other}:1\n$4\t{other}\t%5\t\n$5\t\t%6\t\n')
        run = lambda args, **_: SimpleNamespace(returncode=0, stdout=lines, stderr='')
        found = projects.marks(run, self.home)
        self.assertEqual(found['$3'], {'project': PID, 'revision': 1, 'stale': ['%2', '%4'], 'context': True})
        self.assertEqual(found['$4']['context'], False)
        self.assertNotIn('$5', found)
        self.assertFalse(projects.bundle(other).exists())
        self.assertEqual(projects.marks(lambda args, **_: SimpleNamespace(returncode=1, stdout='', stderr='')), {})

    def test_api_routes(self):
        run = Run()
        handler = Handler('/mobile/api/projects/project?session=%243')
        projects_api.get(handler, run, self.home)
        self.assertEqual(handler.status, 200, handler.body)
        pid = handler.body['id']
        save = Handler('/mobile/api/projects/instructions', {'project': pid, 'text': 'Hi', 'revision': 0, 'session_name': 'web'})
        projects_api.post(save, self.home)
        self.assertEqual((save.status, save.body['revision'], save.body['chars'] > 0), (200, 1, True))
        stale = Handler('/mobile/api/projects/instructions', {'project': pid, 'text': 'Bye', 'revision': 0})
        projects_api.post(stale, self.home)
        self.assertEqual(stale.status, 409)
        bad = Handler('/mobile/api/projects/instructions', {'project': '../../etc', 'text': 'x', 'revision': 1})
        projects_api.post(bad, self.home)
        self.assertEqual(bad.status, 400)
        missing = Handler('/mobile/api/projects/nope', {'project': pid})
        projects_api.post(missing, self.home)
        self.assertEqual(missing.status, 404)
        self.assertEqual(json.loads((projects.bundle(pid) / 'project.json').read_text())['name'], 'web')


    def test_advisor_log_routes_merge_older_lines_and_check_ids(self):
        folder = projects.bundle(PID)
        folder.mkdir(parents=True)
        entry = advisor_log.make('Which cache?\nSecond line', {'status': 'ask_user', 'answer': 'Ask the user.\n' + 'x' * 600,
                                                                 'evidence': 'docs/cache.md'}, 'claude', 'fable', now=time.time())
        older = ['- 2026-01-02 03:04 [decided] Q: Old question -> A: Old answer (codex gpt)',
                 '- 2026-01-02 03:04 [error] Q: Same minute -> A:  (claude fable)',
                 'not a log line', '- 2026-01-02 03:05 [weird] Q: Bad status -> A: x (claude fable)']
        (folder / 'advisor-log.md').write_text('\n'.join(older + [advisor_log.line(entry)]) + '\n')
        (folder / 'advisor-log.jsonl').write_text(json.dumps(entry) + '\n')

        listed = Handler(f'/mobile/api/projects/advisor-log?project={PID}')
        projects_api.get(listed, Run())
        self.assertEqual(listed.status, 200, listed.body)
        rows = listed.body['entries']
        self.assertEqual([(row['status'], row['full']) for row in rows], [('ask_user', True), ('error', False), ('decided', False)])
        self.assertEqual(rows[0]['question'], 'Which cache? Second line')
        self.assertEqual(len(rows[0]['answer']), advisor_log.PREVIEW_ANSWER)
        self.assertEqual((rows[2]['question'], rows[2]['answer'], rows[2]['agent'], rows[2]['model'], rows[2]['id']),
                         ('Old question', 'Old answer', 'codex', 'gpt', ''))
        self.assertEqual(listed.body['keep'], 200)

        one = Handler(f'/mobile/api/projects/advisor-entry?project={PID}&id={entry["id"]}')
        projects_api.get(one, Run())
        self.assertEqual((one.status, one.body), (200, dict(entry, limit=advisor_log.FULL)))
        del entry['cut']  # an entry written before the cut list
        (folder / 'advisor-log.jsonl').write_text(json.dumps(entry) + '\n')
        older_entry = Handler(f'/mobile/api/projects/advisor-entry?project={PID}&id={entry["id"]}')
        projects_api.get(older_entry, Run())
        self.assertEqual(older_entry.body['cut'], [])
        for path, status in ((f'advisor-entry?project={PID}&id=0123456789ab', 404), (f'advisor-entry?project={PID}&id=..%2Fx', 404),
                             ('advisor-log?project=..%2F..%2Fetc', 400), ('advisor-entry?id=0123456789ab', 400)):
            bad = Handler('/mobile/api/projects/' + path)
            projects_api.get(bad, Run())
            self.assertEqual(bad.status, status, path)

    def test_advisor_log_is_empty_without_files_and_ignores_links(self):
        empty = Handler(f'/mobile/api/projects/advisor-log?project={PID}')
        projects_api.get(empty, Run())
        self.assertEqual((empty.status, empty.body['entries']), (200, []))
        folder = projects.bundle(PID)
        folder.mkdir(parents=True)
        secret = Path(self.home) / 'secret.md'
        secret.write_text('- 2026-01-02 03:04 [decided] Q: private -> A: private (claude fable)\n')
        (folder / 'advisor-log.md').symlink_to(secret)
        linked = Handler(f'/mobile/api/projects/advisor-log?project={PID}')
        projects_api.get(linked, Run())
        self.assertEqual(linked.body['entries'], [])

    def test_advisor_log_route_answers_when_a_line_is_hostile(self):
        folder = projects.bundle(PID)
        folder.mkdir(parents=True)
        entry = advisor_log.make('Which cache?', {'status': 'decided', 'answer': 'File.'}, 'claude', 'fable', now=time.time())
        huge = dict(entry, id='aaaaaaaaaaaa', time=10 ** 100)
        (folder / 'advisor-log.jsonl').write_text('\n'.join([json.dumps(huge), '[' * 20000 + ']' * 20000, json.dumps(entry)]) + '\n')
        listed = Handler(f'/mobile/api/projects/advisor-log?project={PID}')
        projects_api.get(listed, Run())
        self.assertEqual((listed.status, [row['id'] for row in listed.body['entries']]), (200, [entry['id']]))

if __name__ == '__main__':
    unittest.main()

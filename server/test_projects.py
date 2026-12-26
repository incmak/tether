import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import fcntl
import io
import json
import os
import re
import shlex
import sys
import tempfile
import time
import unittest
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import advisor_log
import paths
import optimizations
import projects
import projects_api
import prune

PID = 'a1b2c3d4e5f6'
STACK = {'pid': 'b1b2c3d4e5f6', 'name': 'Docs'}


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
        self.assertNotIn('\n### Project notes\n', text)
        self.assertIn('@chat_icon', text)  # agents learn to set their tab icon
        # Count the notes and code paths at a typical install length, not the test or CI folder length.
        code = str(Path(projects.__file__).resolve().parent.parent)
        real = text.replace(str(paths.TETHER), '/srv/user/.tether')
        real = real.replace(code, '/srv/user/apps/tether')
        real = real.replace(paths.AGENT_PYTHON, '/usr/bin/python3')
        # Keep built-in guidance below half of the prompt cap, and default text (with switchable How to work
        # optimizations on) within BUDGET_MAX - BUDGET so the default 4,000-char project budget stays whole.
        self.assertLessEqual(len(real), projects.BUDGET_MAX - projects.BUDGET)
        with mock.patch.object(optimizations, 'enabled', return_value=False):
            builtin = (projects.render(PID).replace(str(paths.TETHER), '/srv/user/.tether')
                       .replace(code, '/srv/user/apps/tether').replace(paths.AGENT_PYTHON, '/usr/bin/python3'))
        self.assertLess(len(builtin), projects.BUDGET_MAX // 2)
        self.assertIn('tether watch add --name N', text)
        self.assertIn('Monitor: under 30 min', text)
        self.assertLess(text.index('## Claims of absence'), text.index('## Watchers'))
        self.assertLess(text.index('## Watchers'), text.index('## New tabs and reviewers'))
        self.assertIn('not evidence of absence', text)
        self.assertIn('add a "Not checked:" line that names it', text)  # B1546: the same marker as the autonomy rule
        self.assertLess(text.index('## Naming tabs'), text.index('## Claims of absence'))
        self.assertLess(text.index('## Claims of absence'), text.index('## New tabs and reviewers'))
        self.assertLess(text.index('## Tab icon'), text.index('## New tabs and reviewers'))
        self.assertLess(text.index('## Tab icon'), text.index('## Naming tabs'))
        self.assertIn('Write a tab\'s name in backticks exactly as tab command `name --pane %N` prints it, not '
                      'from memory, a title or a pane id. If none prints, describe the tab.', text)
        self.assertLess(text.index('## Naming tabs'), text.index('## New tabs and reviewers'))
        self.assertLess(text.index('## Notes'), text.index('## Tab icon'))
        for rule in ('Delegate only when authorized', '--review-it', '--reviews-me', 'start --help', 'wait --help',
                     'Only Tether sends review requests', 'Start your review reply with APPROVED'):
            self.assertIn(rule, text)
        self.assertIn('When asked, run `close --self` (0 schedules close after your reply). '
                      'After verified work, if your reply ends Needs you: no, run `done --self`. '
                      'A new user prompt reopens the tab. Helpers and reviewers skip Done.', text)
        self.assertFalse(projects.has_context(PID, self.home))
        state = projects.state(PID, self.home)
        self.assertEqual((state['chars'], state['fixed_chars'], state['revision']), (0, len(text), 0))
        projects.set_name(PID, 'web')
        projects.mark_seen(PID)
        self.assertFalse(projects.bundle(PID).exists())

    def test_backlog_guidance_defers_to_autonomy(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                text = projects.render(PID, agent)
                backlog_section = text.split('\n## Backlog\n', 1)[1].split('\n## Tether tools\n', 1)[0]
                self.assertIn(
                    '- Work on an item when the user asks, or when your autonomy level tells you to work the backlog. '
                    'Run `start` first. When finished, run `done` with the commit, PR, or outcome.',
                    backlog_section.splitlines(),
                )
                handoff = next(line for line in backlog_section.splitlines()
                               if line.startswith("- An item that is not this tab's task goes to a new tab"))
                for part in ('at every autonomy level, also mid-work', 'First `hand B12`; if refused, pick another.', 'handoff note in the work-notes folder',
                             'what not to redo',
                             'run `start B12` first', 'Report the new tab name',
                             'Hand off one item, then stop.'):
                    self.assertIn(part, handoff)

    def test_tab_commands_hold_the_absolute_cli_path(self):
        # B959: Mak's allow rule matches only the absolute path run as its own command.
        server = Path(projects.__file__).resolve().parent
        tab_cli = f'{paths.AGENT_PYTHON} {server}/agent_tab_cli.py'
        coordinator_cli = f'{paths.AGENT_PYTHON} {server}/agent_coordinator_cli.py'
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                text = projects.render(PID, agent, home=self.home)
                tabs = text.split('\n## New tabs and reviewers\n', 1)[1].split('\n## Backlog\n', 1)[0]
                backlog_section = text.split('\n## Backlog\n', 1)[1].split('\n## Tether tools\n', 1)[0]
                handoff = next(line for line in backlog_section.splitlines() if 'goes to a new tab' in line)
                self.assertIn(f'Run `{tab_cli} start --owner self --name "B12 two to four words" --cwd ITEM_REPO "TASK"` '
                              'as its own command, not after `cd` or `;`.', handoff)
                # The user's allow rule: `<AGENT_PYTHON> <server>/agent_tab_cli.py start *`, not python3.12.
                self.assertRegex(handoff, '`' + re.escape(f'{tab_cli} start ') + '[^`]*`')
                self.assertIn(f'`{tab_cli} start ...` instead of tmux.', tabs)
                self.assertIn('`close --pane %N` closes idle, crashed or verified first-run tabs; '
                              '`dismiss --pane %N` picks Back in Codex app sign-in.', tabs)
                self.assertIn(f'Coordinate tabs: `{coordinator_cli} claim`.', tabs)
                # No backticked command may start with a bare script name.
                self.assertEqual(re.findall(r'`agent_[a-z_]+_cli\.py', text), [])

    def test_agent_python_names_the_system_interpreter_when_it_is_the_same_file(self):
        with tempfile.TemporaryDirectory() as folder:
            real = Path(folder, 'python3.12')
            real.write_text('')
            link = Path(folder, 'python3')
            link.symlink_to(real)
            other = Path(folder, 'other-python')
            other.write_text('')
            # B959: sys.executable is the link target; the allow rule matches only the link name.
            self.assertEqual(paths._agent_python(str(real), str(link)), str(link))
            self.assertEqual(paths._agent_python(str(other), str(link)), str(other))
            self.assertEqual(paths._agent_python(str(real), str(Path(folder, 'missing'))), str(real))

    def test_tether_tools_guidance_is_separate_from_backlog(self):
        reminder_cli = Path(projects.__file__).resolve().with_name('agent_reminder_cli.py')
        command = shlex.join((paths.AGENT_PYTHON, str(reminder_cli)))
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                text = projects.render(PID, agent, home=self.home)
                backlog_text, heading, tools = text.partition('\n## Tether tools\n')
                self.assertTrue(heading)
                self.assertNotIn('agent_reminder_cli.py', backlog_text.split('\n## Backlog\n', 1)[1])
                self.assertIn(f'`{command} add "text" --at "YYYY-MM-DD HH:MM"`', tools)
                self.assertIn('`tether tools`', tools)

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

    def test_small_budget_cuts_instructions_and_keeps_all_builtin_guidance(self):
        projects.set_instructions(PID, 'Use pnpm.', 0)
        projects.set_name(PID, 'web')
        full = projects.render(PID)
        projects.set_budget(PID, 1000, 1)
        instructions = 'Use pnpm.\n' * 1000 + 'End of instructions.'
        projects.set_instructions(PID, instructions, 2)
        state = projects.state(PID, self.home)
        preview = state['preview']
        intro, rules = full.split('\n## Instructions\nUse pnpm.\n')
        self.assertTrue(preview.startswith(intro))
        self.assertTrue(preview.endswith(rules))
        self.assertIn('\n## Instructions\nUse pnpm.\n', preview)
        self.assertIn('Cut to fit', preview)
        self.assertNotIn('End of instructions.', preview)
        self.assertLessEqual(state['chars'], 1000)
        self.assertEqual(state['chars'] + state['fixed_chars'], len(preview))
        self.assertEqual(state['budget'], 1000)
        self.assertEqual(projects.instructions(PID), instructions + '\n')

    def test_full_prompt_stays_under_the_cap_with_the_largest_budget(self):
        projects.set_instructions(PID, 'Use pnpm.\n' * 1000, 0)
        projects.set_budget(PID, 10000, 1)
        state = projects.state(PID, self.home)
        self.assertLessEqual(len(state['preview']), 10000)
        self.assertGreater(len(state['preview']), 9900)
        self.assertIn('Cut to fit', state['preview'])
        self.assertIn('\n## Backlog\n', state['preview'])
        self.assertEqual(projects.meta(PID)['budget'], 10000)
        with self.assertRaises(projects.ProjectError):
            projects.set_budget(PID, 50000, 2)

    def test_default_budget_keeps_notes_and_instructions_with_long_paths(self):
        short_tether = paths.TETHER
        # Fixed paths of a typical install, so the real checkout and interpreter paths of the test run do not count (B291).
        short_checkout, short_python = Path('/srv/user/apps/tether'), Path('/usr/bin/python3')
        # About 150 more characters per path, 7 path copies in all. The guidance stays under BUDGET_MAX - BUDGET,
        # so the default budget must stay whole. Before 8127a1b the guidance used the budget and cut the notes.
        long_tether = short_tether / ('state-' + 'x' * 144)
        long_checkout = short_checkout / ('checkout-' + 'x' * 141)
        long_python = short_python.parent / ('python-' + 'x' * 143) / short_python.name
        stack = {'pid': 'b1b2c3d4e5f6', 'name': 'Docs'}
        instructions = 'Use pnpm.'
        project_note = '# Setup\nRun make.'
        stack_note = '# Chart\nUse the bar chart.'

        for tether in (short_tether, long_tether):
            with mock.patch.object(paths, 'TETHER', tether):
                projects.set_instructions(PID, instructions, 0)
                projects.write_note(PID, 'setup.md', project_note)
                projects.write_note(stack['pid'], 'chart.md', stack_note)

        for group in (None, stack):
            with self.subTest(group=group):
                rendered = {}
                for name, tether, checkout, python in (('short', short_tether, short_checkout, short_python),
                                                       ('long', long_tether, long_checkout, long_python)):
                    with (
                        mock.patch.object(projects, '__file__', str(checkout / 'server/projects.py')),
                        mock.patch.object(sys, 'executable', str(python)),
                        mock.patch.object(paths, 'TETHER', tether),
                    ):
                        rendered[name] = projects.render(PID, home=self.home, group=group)
                short, long = rendered['short'], rendered['long']

                self.assertNotIn('Cut to fit', long)
                self.assertNotIn('Cut to fit', short)
                self.assertIn(f'\n## Instructions\n{instructions}\n', short)
                self.assertIn(f'\n#### setup.md\n{project_note}\n', short)
                if group:
                    self.assertIn(f'\n#### chart.md\n{stack_note}\n', short)
                normalized = long.replace(str(long_tether), str(short_tether))
                normalized = normalized.replace(str(long_checkout), str(short_checkout))
                normalized = normalized.replace(str(long_python), str(short_python))
                self.assertEqual(normalized, short)

    def _content(self, group=None):
        """The rendered text and the part of it that uses the project budget."""
        prompt, fixed = projects._render(PID, projects._settings_snapshot(PID, self.home), self.home, group)
        return prompt, len(prompt) - fixed

    def test_long_instructions_leave_room_for_the_stack_identity(self):
        opening = 'Use the shared test fixtures.\n'
        projects.set_instructions(PID, opening + ('x\n' * 10000)[:20000 - len(opening)], 0)
        projects.set_instructions(STACK['pid'], 'Stack rule.', 0)
        for budget in (1000, 4000):
            with self.subTest(budget=budget):
                projects.set_budget(PID, budget, projects.meta(PID)['revision'])
                text, used = self._content(STACK)
                self.assertLessEqual(used, budget)
                self.assertIn('## Instructions\n' + opening, text)
                self.assertIn('Cut to fit', text)
                self.assertIn('## Stack: Docs\n', text)
                self.assertIn(f'Stack folder: {projects.bundle(STACK["pid"])}\n', text)
                self.assertIn(f'{projects.bundle(PID)}/notes/', text)
                self.assertIn('## Backlog\n', text)  # Tether's rules stay whole

    def test_large_budget_keeps_the_heading_order(self):
        projects.set_budget(PID, 10000, 0)
        projects.set_instructions(PID, 'Project rule.', 1)
        projects.set_instructions(STACK['pid'], 'Stack rule.', 0)
        (self.home / 'spec.md').write_text('Spec')
        projects.pin(PID, '~/spec.md', 'link', 2, self.home)
        projects.pin(STACK['pid'], '~/spec.md', 'link', 1, self.home)
        text = projects.render(PID, home=self.home, group=STACK)
        self.assertNotIn('Cut to fit', text)
        self.assertEqual([line for line in text.splitlines() if line.startswith('#')], [
            '# Tether project', '## Notes', '## Instructions', '## Pinned files',
            '## Stack: Docs', '### Stack instructions', '### Stack pinned files',
            '## Tab icon', '## How to work', '## Naming tabs', '## Claims of absence', '## Watchers',
            '## New tabs and reviewers', '## Backlog', '## Tether tools',
        ])

    def test_how_to_work_lines_follow_their_switches(self):
        self.assertEqual(len(optimizations.AMBITION_LINES), 3)
        for agent in ('claude', 'codex', 'antigravity'):
            text = projects.render(PID, agent)
            self.assertIn('## How to work\n', text)
            for line in (*optimizations.SIMPLE_AND_RIGHT_LINES, *optimizations.AMBITION_LINES):
                self.assertIn(line, text)
        for off, kept, dropped, has_heading in [
            ({optimizations.SIMPLE_AND_RIGHT}, optimizations.AMBITION_LINES, optimizations.SIMPLE_AND_RIGHT_LINES, True),
            ({optimizations.AMBITION}, optimizations.SIMPLE_AND_RIGHT_LINES, optimizations.AMBITION_LINES, True),
            ({optimizations.SIMPLE_AND_RIGHT, optimizations.AMBITION}, (),
             (*optimizations.SIMPLE_AND_RIGHT_LINES, *optimizations.AMBITION_LINES), False),
        ]:
            with self.subTest(off=sorted(off)):
                with mock.patch.object(optimizations, 'enabled', side_effect=lambda id, off=off: id not in off):
                    text = projects.render(PID)
                self.assertEqual('## How to work' in text, has_heading)
                for line in kept:
                    self.assertIn(line, text)
                for line in dropped:
                    self.assertNotIn(line, text)

    def test_ambition_toggle_persists_to_fresh_renders_for_all_agents(self):
        def post_opt(on):
            payload = json.dumps({'target': 'optimization', 'id': optimizations.AMBITION, 'on': on}).encode()
            handler = mock.Mock(headers={'Content-Length': str(len(payload))}, rfile=io.BytesIO(payload))
            with mock.patch('codex_level._record_setting'):
                optimizations.post(handler)
            self.assertEqual(handler.respond.call_args.args[0], 200)

        post_opt(False)
        for agent in ('claude', 'codex', 'antigravity'):
            text = projects.render(PID, agent)
            for line in optimizations.SIMPLE_AND_RIGHT_LINES:
                self.assertIn(line, text)
            for line in optimizations.AMBITION_LINES:
                self.assertNotIn(line, text)
        post_opt(True)
        for agent in ('claude', 'codex', 'antigravity'):
            text = projects.render(PID, agent)
            for line in (*optimizations.SIMPLE_AND_RIGHT_LINES, *optimizations.AMBITION_LINES):
                self.assertIn(line, text)

    def test_state_reports_the_usable_maximum_without_rewriting_the_budget(self):
        for saved in (4000, 8000):
            with self.subTest(saved=saved):
                projects.set_budget(PID, saved, projects.meta(PID)['revision'])
                metadata = projects.bundle(PID) / 'project.json'
                before = metadata.read_bytes()
                state = projects.state(PID, self.home)
                self.assertEqual(state['usable_budget_max'], projects.BUDGET_MAX - state['fixed_chars'])
                self.assertEqual(state['budget'], saved)
                self.assertEqual(metadata.read_bytes(), before)

    def test_state_keeps_the_usable_maximum_at_least_the_minimum(self):
        fixed_chars = len(projects.render(PID, home=self.home))
        with mock.patch.object(projects, 'BUDGET_MAX', fixed_chars + 500):
            state = projects.state(PID, self.home)
        self.assertEqual(state['usable_budget_max'], projects.BUDGET_MIN)
        self.assertLessEqual(len(state['preview']), fixed_chars + 500)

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

    def test_notes_list_new_badge_and_soft_delete(self):
        self.assertFalse(projects.has_notes(PID))
        projects.write_note(PID, 'MEMORY.md', '- [Build](build.md)\n')
        self.assertTrue(projects.has_notes(PID))
        projects.write_note(PID, 'build.md', '---\nname: build\ndescription: How to build\n---\nRun make.\n')
        names = {item['name']: item for item in projects.notes(PID)}
        self.assertEqual(names['build.md']['title'], 'build')
        self.assertTrue(names['build.md']['new'])
        projects.mark_seen(PID)
        self.assertFalse(any(item['new'] for item in projects.notes(PID)))
        claude, codex = projects.render(PID, 'claude'), projects.render(PID, 'codex')
        self.assertEqual(claude, codex)
        self.assertIn('\n#### MEMORY.md\n', claude)
        self.assertIn('Run make.', claude)
        self.assertIn('Keep your own memory as before.', claude)
        projects.delete_note(PID, 'build.md', projects.read_note(PID, 'build.md')['revision'])
        self.assertEqual([item['name'] for item in projects.notes(PID)], ['MEMORY.md'])
        self.assertEqual(len(list((projects.bundle(PID) / 'notes/.trash').iterdir())), 1)
        for bad in ('../x.md', 'a/b.md', 'x.txt', '.hidden.md'):
            with self.assertRaises(projects.ProjectError):
                projects.write_note(PID, bad, 'x')

    def test_only_five_newest_notes_have_text(self):
        for at in range(7):
            projects.write_note(PID, f'n{at}.md', f'# Note {at}\nbody {at}\n')
            os.utime(projects.bundle(PID) / f'notes/n{at}.md', (time.time() + at, time.time() + at))
        text = projects.render(PID, 'codex')
        self.assertEqual(text.count('\n#### n'), 5)
        self.assertIn('- n0.md: Note 0', text)
        self.assertNotIn('body 0', text)

    def test_a_cut_with_little_room_keeps_the_heading_line(self):
        note = '\n[Cut to fit the project size limit. The full text is in the project folder.]\n'
        for heading in ('\n### Project notes\n', '\n### Stack notes\n', '\n## Instructions\n'):
            with self.subTest(heading=heading):
                part = heading + '\n#### a.md\n' + 'body\n' * 200
                for room in (len(heading) + len(note), 150, 200):
                    fitted = projects._fit([((1, 0), 'x' * 100), ((4, 0), part), ((5, 0), 'later')], 100 + room)
                    self.assertEqual(fitted, ['x' * 100, heading + note, ''])
        # No heading, or no room for it: the marker alone still says that text was cut.
        self.assertEqual(projects._fit([((4, 0), 'plain\n' + 'body\n' * 100)], 150), [note])
        self.assertEqual(projects._fit([((4, 0), '\n### Project notes\n' + 'body\n' * 100)], len(note) + 5), [note])

    def test_start_text_keeps_the_doing_marker_of_a_long_title(self):
        import backlog
        title = 'Long backlog title ' * 5 + 'end'  # 98 characters
        backlog.add(title, project='tether')
        backlog.hand('B1', 'claude · tmux $9 · pane %4 · chat first', '%4', 'first')
        text = projects.render(PID, home=self.home, backlog_project='tether')
        shown = next(line for line in text.splitlines() if line.startswith('- B1 '))
        self.assertTrue(shown.endswith(' [doing: claude · pane %4]'), shown)
        self.assertIn(title[:95], shown)

    def test_repository_excerpts_keep_shared_and_stack_notes_and_legacy_titles(self):
        projects.set_instructions(PID, 'Pinned instruction', 0)
        projects.write_note(STACK['pid'], 'context.md', '# Stack\nStack detail')
        projects.write_note(PID, 'old.md', '# Legacy\nLegacy detail')
        for repo in ('game', 'tether', '*'):
            name = 'shared' if repo == '*' else repo
            projects.write_note(PID, name + '.md', f'# {name}\nRepository: {repo}\n{name} detail')
        for repo, other in [('game', 'tether'), ('tether', 'game')]:
            text = projects.render(PID, group=STACK, backlog_project=repo)
            for field in ('Pinned instruction', 'Stack detail', 'shared detail', repo + ' detail', 'old.md: Legacy',
                          other + '.md: ' + other):
                self.assertIn(field, text)
            self.assertNotIn(other + ' detail', text)
            self.assertNotIn('Legacy detail', text)
        self.assertIn('Legacy detail', projects.render(PID))

    def test_only_the_first_nonblank_line_after_the_title_can_scope_a_note(self):
        projects.write_note(PID, 'match.md', '# Project\n  \n\nRepository: tether\nLocal detail')
        projects.write_note(PID, 'all.md', '# Shared\n\nRepository: *\nGlobal detail')
        projects.write_note(PID, 'body.md', '# Example\nText\nRepository: tether\nExample detail')
        text = projects.render(PID, backlog_project='tether')
        self.assertIn('Local detail', text)
        self.assertIn('Global detail', text)
        self.assertNotIn('Example detail', text)
        self.assertIn('body.md: Example', text)

    def test_default_budget_fits_all_five_excerpts_before_the_older_notes_list(self):
        for at in range(30):
            projects.write_note(PID, f'n{at}.md', f'# Note {at}\nRepository: tether\n' + f'body {at} ' * 100)
            mtime = 1700000000 + at
            os.utime(projects.bundle(PID) / f'notes/n{at}.md', (mtime, mtime))
        items = [f'B{at} ' + 'Backlog item. ' * 7 for at in range(5)]
        with mock.patch('backlog.summary', return_value=(items, len(items))):
            text = projects.render(PID, home=self.home, backlog_project='tether')
        self.assertLess(text.index('## Backlog'), text.index('### Open backlog items (5)'))
        self.assertLess(text.index('### Open backlog items (5)'), text.index('## Tether tools'))
        for at in range(25, 30):
            self.assertIn(f'\n#### n{at}.md\n# Note {at}\nRepository: tether\nbody {at} ', text)
        self.assertIn('[Cut to fit the project size limit.', text)
        self.assertLessEqual(len(text) - projects.state(PID, self.home)['fixed_chars'], projects.BUDGET)

    def test_default_budget_fits_instructions_pin_five_excerpts_and_two_older_titles(self):
        instructions = 'Use the project notes. ' * 9
        projects.set_instructions(PID, instructions, 0)
        (self.home / 'guide.md').write_text('Guide')
        projects.pin(PID, '~/guide.md', 'link', 1, self.home)
        for at in range(7):
            projects.write_note(PID, f'n{at}.md', f'# Note {at}\n' + f'body {at} ' * 100)
            mtime = 1700000000 + at
            os.utime(projects.bundle(PID) / f'notes/n{at}.md', (mtime, mtime))
        text = projects.render(PID, home=self.home)
        self.assertIn(f'\n## Instructions\n{instructions.strip()}\n', text)
        self.assertIn('\n- guide.md: ~/guide.md\n', text)
        self.assertIn('\n### Project notes\n\n#### n6.md\n', text)
        for at in range(2, 7):
            self.assertIn(f'\n#### n{at}.md\n# Note {at}\nbody {at} ', text)
        self.assertTrue(text.endswith('\nOlder notes:\n- n1.md: Note 1\n- n0.md: Note 0\n'))

    def test_long_instructions_win_the_default_budget_over_note_excerpts(self):
        opening = 'Use the project guide.\n'
        instructions = opening + 'x' * (20000 - len(opening))
        projects.set_instructions(PID, instructions, 0)
        projects.write_note(PID, 'setup.md', '# Setup\nRun make.')
        text = projects.render(PID, home=self.home)
        self.assertIn(f'\n## Instructions\n{opening}[Cut to fit the project size limit.', text)
        self.assertNotIn(instructions, text)
        self.assertNotIn('\n#### setup.md\n', text)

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
        self.assertEqual(found['$3'], {'project': PID, 'revision': 1, 'stale': ['%2', '%4'], 'moved': ['%4'], 'context': True})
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

    def open_note(self, name, pid=PID):
        request = Handler(f'/mobile/api/projects/note?project={pid}&name={name}')
        projects_api.get(request, home=self.home)
        self.assertEqual(request.status, 200, request.body)
        return request.body

    def change_note(self, action, name, *, pid=PID, **body):
        request = Handler(f'/mobile/api/projects/{action}', {'project': pid, 'name': name, **body})
        projects_api.post(request, self.home)
        return request

    def test_note_saves_require_the_opened_revision(self):
        name = 'shared.md'
        projects.write_note(PID, name, 'Original')
        first, second = self.open_note(name), self.open_note(name)
        saved = self.change_note('note', name, note_revision=first.get('revision'), text='Writer A')
        self.assertEqual(saved.status, 200, saved.body)
        stale = self.change_note('note', name, note_revision=second.get('revision'), text='Writer B')
        self.assertEqual(stale.status, 409, stale.body)
        self.assertEqual(self.open_note(name)['text'], 'Writer A')
        updated = self.change_note('note', name, note_revision=saved.body['revision'], text='Writer A again')
        self.assertEqual(updated.status, 200, updated.body)
        for action in ('note', 'note-delete'):
            missing = self.change_note(action, name, text='from an older browser')
            self.assertEqual(missing.status, 409, missing.body)
        self.assertEqual(self.open_note(name)['text'], 'Writer A again')

    def test_stale_stack_note_does_not_delete_or_recreate_a_note(self):
        pid, name = STACK['pid'], 'research.md'
        projects.write_note(pid, name, 'Original')
        old = self.open_note(name, pid)
        path = projects.bundle(pid) / 'notes' / name
        path.write_text('Agent edit')
        stale = self.change_note('note-delete', name, pid=pid, note_revision=old.get('revision'))
        self.assertEqual(stale.status, 409, stale.body)
        self.assertEqual(path.read_text(), 'Agent edit')
        current = self.open_note(name, pid)
        removed = self.change_note('note-delete', name, pid=pid, note_revision=current['revision'])
        self.assertEqual(removed.status, 200, removed.body)
        for revision in (old['revision'], current['revision'], None):
            stale = self.change_note('note', name, pid=pid, note_revision=revision, text='Unsaved draft')
            self.assertEqual(stale.status, 409, stale.body)
            self.assertFalse(path.exists())
        self.assertEqual((path.parent / '.trash' / removed.body['trash']).read_text(), 'Agent edit')
        path.write_text('Agent edit')  # A new note can reuse the old name and text.
        stale = self.change_note('note-delete', name, pid=pid, note_revision=current['revision'])
        self.assertEqual(stale.status, 409, stale.body)
        self.assertEqual(path.read_text(), 'Agent edit')

    def test_over_limit_notes_are_read_only_and_keep_all_bytes(self):
        inputs = ('a' * 100_000 + 'hidden-tail!!', '🙂' * 100_000 + '字')
        folder = projects.bundle(PID) / 'notes'
        folder.mkdir(parents=True)
        for index, original in enumerate(inputs):
            with self.subTest(length=len(original), tail=original[-1]):
                name = f'long-{index}.md'
                path = folder / name
                path.write_text('before the agent edit')
                old = self.open_note(name)
                path.write_text(original)
                opened = self.open_note(name)
                self.assertEqual(opened['text'], original[:100_000])
                for revision in (opened.get('revision'), old.get('revision')):
                    edited = self.change_note('note', name, note_revision=revision, text='b' + opened['text'][1:])
                    self.assertEqual(edited.status, 409, edited.body)
                    removed = self.change_note('note-delete', name, note_revision=revision)
                    self.assertEqual(removed.status, 409, removed.body)
                self.assertIsNone(opened['revision'])
                self.assertIn('100,000', opened['read_only'])
                self.assertEqual(path.read_bytes(), original.encode())

    def test_note_with_invalid_utf8_is_read_only(self):
        name = 'invalid.md'
        projects.write_note(PID, name, 'Original')
        old = self.open_note(name)
        path = projects.bundle(PID) / 'notes' / name
        data = b'# A note\n\xff\nHidden tail'
        path.write_bytes(data)
        opened = self.open_note(name)
        self.assertIsNone(opened['revision'])
        self.assertIn('UTF-8', opened['read_only'])
        saved = self.change_note('note', name, note_revision=old['revision'], text=opened['text'])
        self.assertEqual(saved.status, 409, saved.body)
        self.assertEqual(path.read_bytes(), data)

    def test_note_limit_allows_a_complete_unicode_edit(self):
        name = 'unicode.md'
        original = '🙂' * 100_000
        projects.write_note(PID, name, original)
        opened = self.open_note(name)
        self.assertEqual(opened['text'], original)
        replacement = '漢' + original[1:]
        saved = self.change_note('note', name, note_revision=opened.get('revision'), text=replacement)
        self.assertEqual(saved.status, 200, saved.body)
        self.assertEqual(self.open_note(name), {'name': name, 'text': replacement, 'revision': saved.body['revision']})

    def run_after_note_lock(self, change, before_release):
        """Wait for the OS to report contention before changing the fixture under the lock."""
        blocked = Future()
        flock = fcntl.flock

        def observe_wait(fd, mode):
            try:
                flock(fd, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                blocked.set_result(None)
                flock(fd, mode)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with projects.note_write_lock(PID), mock.patch.object(fcntl, 'flock', side_effect=observe_wait):
                result = pool.submit(change)
                completed, _ = wait((blocked, result), timeout=5, return_when=FIRST_COMPLETED)
                self.assertIn(blocked, completed, 'The mutation must wait on the project note lock.')
                before_release()
            return result.result(timeout=5)

    def test_note_mutations_recheck_the_revision_under_the_shared_lock(self):
        for action in ('note', 'note-delete'):
            with self.subTest(action=action):
                name = f'{action}.md'
                projects.write_note(PID, name, 'Original')
                revision = self.open_note(name)['revision']
                path = projects.bundle(PID) / 'notes' / name
                body = {'text': 'Writer B'} if action == 'note' else {}
                answer = self.run_after_note_lock(
                    lambda: self.change_note(action, name, note_revision=revision, **body),
                    lambda: path.write_text('Writer A'),
                )
                self.assertEqual(answer.status, 409, answer.body)
                self.assertEqual(path.read_text(), 'Writer A')

    def flagged_note(self):
        self.enterContext(mock.patch.object(paths, 'CONFIG', self.home.parent / 'config'))
        name = 'old.md'
        projects.write_note(PID, name, 'Original')
        path = projects.bundle(PID) / 'notes' / name
        now = time.time()
        old = now - (prune.NOTE_DAYS + 1) * prune.DAY
        os.utime(path, (old, old))
        prune.check(now)
        return path, now, prune.state(now)['notes'][0]['mark']

    def test_upkeep_removal_waits_for_the_note_lock_and_checks_the_new_text(self):
        path, now, mark = self.flagged_note()

        def edit_old_note():
            mtime = path.stat().st_mtime_ns
            path.write_text('Agent edit')
            os.utime(path, ns=(mtime, mtime))  # Still old enough to be flagged.

        with self.assertRaisesRegex(prune.PruneError, 'changed after the list loaded') as failed:
            self.run_after_note_lock(lambda: prune.remove('note', PID, path.name, mark, now), edit_old_note)
        self.assertEqual(failed.exception.status, 409)
        self.assertEqual(path.read_text(), 'Agent edit')
        self.assertEqual(prune.state(now)['removed'], [])

    def test_upkeep_restore_waits_for_the_note_lock_and_keeps_a_new_note(self):
        path, now, mark = self.flagged_note()
        token = prune.remove('note', PID, path.name, mark, now)
        trashed = next((path.parent / '.trash').iterdir())

        with self.assertRaisesRegex(prune.PruneError, 'exists now') as failed:
            self.run_after_note_lock(lambda: prune.restore(token, now), lambda: path.write_text('New note'))
        self.assertEqual(failed.exception.status, 409)
        self.assertEqual(path.read_text(), 'New note')
        self.assertEqual(trashed.read_text(), 'Original')
        self.assertEqual([record['token'] for record in prune.state(now)['removed']], [token])

    def test_note_save_rechecks_before_publishing_staged_text(self):
        name = 'agent-edits.md'
        projects.write_note(PID, name, 'Original')
        revision = self.open_note(name)['revision']
        path = projects.bundle(PID) / 'notes' / name
        original_check = projects._check_note_identity

        def another_writer(target, before):
            path.write_text('Agent edit during save')
            original_check(target, before)

        with mock.patch.object(projects, '_check_note_identity', side_effect=another_writer):
            saved = self.change_note('note', name, note_revision=revision, text='Browser edit')
        self.assertEqual(saved.status, 409, saved.body)
        self.assertEqual(path.read_text(), 'Agent edit during save')
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_note_delete_rechecks_before_moving_it_to_trash(self):
        name = 'agent-edits.md'
        projects.write_note(PID, name, 'Original')
        revision = self.open_note(name)['revision']
        path = projects.bundle(PID) / 'notes' / name
        trash_name = projects.trash_name

        def agent_edit(note):
            path.write_text('Agent edit before trash')
            return trash_name(note)

        with mock.patch.object(projects, 'trash_name', side_effect=agent_edit):
            removed = self.change_note('note-delete', name, note_revision=revision)
        self.assertEqual(removed.status, 409, removed.body)
        self.assertEqual(path.read_text(), 'Agent edit before trash')
        self.assertEqual(list((path.parent / '.trash').iterdir()), [])

    def test_linked_note_folders_open_read_only_and_refuse_writes(self):
        name = 'shared.md'
        original = '# Shared\nThe complete note.\n'
        projects.write_note(PID, name, original)
        revision = self.open_note(name)['revision']
        target = projects.bundle(PID)
        linked_project, linked_notes = STACK['pid'], 'c1b2c3d4e5f6'
        projects.bundle(linked_project).symlink_to(target, target_is_directory=True)
        projects.bundle(linked_notes).mkdir()
        (projects.bundle(linked_notes) / 'notes').symlink_to(target / 'notes', target_is_directory=True)

        for pid in (linked_project, linked_notes):
            with self.subTest(project=pid):
                self.assertEqual([note['name'] for note in projects.notes(pid)], [name])
                opened = self.open_note(name, pid)
                self.assertEqual(opened['text'], original)
                self.assertIsNone(opened['revision'])
                self.assertIn('linked folder', opened['read_only'])
                for action in ('note', 'note-delete'):
                    answer = self.change_note(action, name, pid=pid, note_revision=revision, text='Browser edit')
                    self.assertEqual(answer.status, 400, answer.body)
                    self.assertIn('notes folder is a link', answer.body['error'])
                with self.assertRaisesRegex(projects.ProjectError, 'notes folder is a link'):
                    projects.write_note(pid, 'new.md', 'Agent note')
        self.assertEqual(list((target / 'notes').iterdir()), [target / 'notes' / name])
        self.assertEqual((target / 'notes' / name).read_text(), original)

    def test_note_delete_refuses_a_linked_trash_folder(self):
        name = 'original.md'
        projects.write_note(PID, name, 'Original')
        revision = self.open_note(name)['revision']
        folder = projects.bundle(PID) / 'notes'
        other = self.home / 'other'
        other.mkdir()
        (folder / '.trash').symlink_to(other, target_is_directory=True)

        removed = self.change_note('note-delete', name, note_revision=revision)
        self.assertEqual(removed.status, 400, removed.body)
        self.assertIn('trash folder is a link', removed.body['error'])
        self.assertEqual((folder / name).read_text(), 'Original')
        self.assertEqual(list(other.iterdir()), [])

    def test_a_directory_named_like_a_note_returns_404(self):
        folder = projects.bundle(PID) / 'notes' / 'folder.md'
        folder.mkdir(parents=True)
        request = Handler(f'/mobile/api/projects/note?project={PID}&name={folder.name}')
        projects_api.get(request, home=self.home)
        self.assertEqual(request.status, 404, request.body)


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

    def test_shared_keeps_and_wins_appear_capped_and_respect_budget_and_preview(self):
        import lessons
        self.enterContext(mock.patch.object(paths, 'CONFIG', self.home.parent / 'config'))
        self.enterContext(mock.patch.object(paths, 'CACHE', self.home.parent / 'cache'))
        other = '012345abcdef'
        (paths.TETHER / 'projects' / other).mkdir(parents=True)
        projects.set_name(other, 'OtherProj')
        keep = lessons.add(other, 'When measuring parsers, use versioned real fixtures.', 'keep', 'user', 'claude')['lesson']
        lessons.keep(other, keep['id'])
        lessons.promote(other, keep['id'])
        win = lessons.add_win(other, 'Span matching raised recall from 21% to 88%.', '344 prompts')['win']
        lessons.promote_win(other, win['id'])

        # Project preview and plain render() show the section without logging a tab exposure or creating PID's folder.
        preview = projects.state(PID, self.home)['preview']
        self.assertIn('\n## Shared lessons and wins\n', preview)
        self.assertIn(f'- Keep ({keep["id"]}): {keep["text"]}', preview)
        self.assertIn(f'- Win ({win["id"]}, OtherProj): {win["text"]} (verified: {win["proof"]})', preview)
        self.assertFalse(projects.bundle(PID).exists())
        self.assertIn(win['id'], projects.render(PID, 'claude', home=self.home))
        self.assertEqual(lessons.measure(days=14)['exposures']['count'], 0)

        # New-tab renders (record_shared=True) log exposures and survive many project notes (priority 3 vs 4).
        for at in range(10):
            projects.write_note(PID, f'n{at}.md', f'# Note {at}\n' + f'body {at} ' * 120)
        for index, agent in enumerate(('claude', 'codex', 'antigravity')):
            rendered = projects.render(PID, agent, home=self.home, record_shared=True, session=f's-{index}')
            self.assertIn('## Shared lessons and wins', rendered)
            self.assertIn(win['id'], rendered)
            self.assertLess(rendered.index('## Tether tools'), rendered.index('## Shared lessons and wins'))
            self.assertLess(rendered.index('## Shared lessons and wins'), rendered.index('### Project notes'))
        _, mark = projects.render_with_revision(PID, 'antigravity', home=self.home, record_shared=True, session='s-3')
        self.assertTrue(mark.startswith(f'{PID}:'))
        self.assertEqual(lessons.measure(days=14)['exposures']['count'], 4)

        # Damaged UTF-8 in exposure log above trim threshold must never break render().
        lessons.exposure_path().write_bytes(b'\xff\xfe\x00corrupt\n' * 10)
        with mock.patch.object(lessons, 'EXPOSURE_TRIM_BYTES', 10):
            recovered = projects.render(PID, 'claude', home=self.home, record_shared=True, session='s-4')
        self.assertIn('## Shared lessons and wins', recovered)
        self.assertEqual(lessons.measure(days=14)['exposures']['count'], 1)

        # Tight budget with large instructions drops shared items and logs no exposure for them.
        projects.set_budget(PID, 1000, projects.meta(PID)['revision'])
        projects.set_instructions(PID, 'Use pnpm.\n' * 300, projects.meta(PID)['revision'])
        tight = projects.render(PID, 'claude', home=self.home, record_shared=True, session='s-5')
        self.assertNotIn(win['id'], tight)
        self.assertNotIn(keep['id'], tight)
        self.assertEqual(lessons.measure(days=14)['exposures']['count'], 1)

        # Turning learning off removes the shared section completely.
        projects.set_budget(PID, 4000, projects.meta(PID)['revision'])
        projects.set_instructions(PID, 'Short.', projects.meta(PID)['revision'])
        lessons.set_enabled(False)
        self.assertNotIn('## Shared lessons and wins', projects.render(PID, 'claude', home=self.home))

if __name__ == '__main__':
    unittest.main()

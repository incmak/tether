import io
import json
import subprocess
import unittest
from unittest import mock
from urllib.parse import urlencode

import agents
import areas
import areas_api
import groups_api
import paths
import prefs_sync
import project_launch
import projects
import projects_api
import server
from test_groups import Bundles, Handler, PID

STACK = 'b1b2c3d4e5f6'


class Run:
    def __init__(self):
        self.name = 'Work'
        self.area = ''
        self.stack = json.dumps([{'id': 'gaaaaaaaa', 'name': 'Docs', 'project': STACK}])
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        if args[1] == 'display-message':
            if args[4] != '$3:' or self.name is None:
                return subprocess.CompletedProcess(args, 1, '', 'no session')
            values = {'#{session_id}': '$3', '#{session_name}': self.name,
                      '#{@project}': PID, '#{@area}': self.area, '#{@groups}': self.stack}
            return subprocess.CompletedProcess(args, 0, '\t'.join(values[field] for field in args[-1].split('\t')) + '\n', '')
        if args[1:5] == ['set-option', '-t', '$3', '@area']:
            self.area = args[-1]
            return subprocess.CompletedProcess(args, 0, '', '')
        raise AssertionError(args)


class AreaTests(Bundles):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(prefs_sync, 'FILE', paths.CACHE / 'prefs.json'))
        self.group = {'id': 'work', 'name': 'Work group'}
        prefs_sync.save({'groups': [self.group], 'groupOf': {'$3': 'work'}})
        self.run = Run()

    def test_resolution_uses_only_explicit_live_membership(self):
        self.assertIsNone(areas.resolve('$3', self.run))  # groupOf still has $3
        self.run.area = 'work'
        self.assertIsNone(areas.resolve('$3', self.run))  # no bundle
        pid = areas.context('work')
        self.assertEqual(areas.context('work'), pid)
        self.assertTrue((projects.bundle(pid) / 'notes').is_dir())
        self.assertEqual(projects.meta(pid)['name'], 'Work group')
        self.assertEqual(areas.resolve('$3', self.run), dict(self.group, pid=pid))
        for raw, expected in (('unknown', 'unknown'), ('-', '-'), (' work', ''), ('bad/area', ''), ('', '')):
            with self.subTest(raw=raw):
                self.run.area = raw
                self.assertEqual(areas.read('$3', self.run), expected)
                self.assertIsNone(areas.resolve('$3', self.run))
        self.assertIsNone(areas.resolve('$9', self.run))
        self.assertIsNone(areas.resolve('$3', mock.Mock(side_effect=OSError)))
        self.run.area = 'work'
        prefs_sync.save({'groups': [self.group, self.group]})
        self.assertIsNone(areas.resolve('$3', self.run))
        with self.assertRaises(projects.ProjectError) as duplicate:
            areas.assign('$3', 'work', 'Work', self.run)
        self.assertEqual(duplicate.exception.status, 400)

    def test_assign_and_context_routes(self):
        self.run.name = 'Work\t2026'
        for session, name, group, status in (('$3', 'Work\t2026', 'work', 200),
                                             ('$3', 'Work', '', 409), ('$9', 'Work\t2026', '', 404),
                                             ('$3', 'Work\t2026', 'missing', 400), ('$3', 'Work\t2026', '-', 400),
                                             ('$3', 'Work\t2026', {'id': 'work'}, 400)):
            handler = Handler(areas_api.ASSIGN, dict(session=session, name=name, group=group))
            areas_api.post(handler, self.run)
            self.assertEqual(handler.status, status, handler.body)
            self.assertEqual(self.run.area, 'work')
        handler = Handler(areas_api.ASSIGN, {'session': '$3', 'name': self.run.name, 'group': ''})
        areas_api.post(handler, self.run)
        self.assertEqual((handler.status, self.run.area), (200, '-'))
        handler = Handler(areas_api.CONTEXT, {'group': 'work'})
        areas_api.post(handler, self.run, self.home)
        pid = handler.body['id']
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.body, dict(projects.state(pid, self.home), group_name='Work group'))
        handler = Handler(areas_api.CONTEXT, {'group': 'missing'})
        areas_api.post(handler, self.run)
        self.assertEqual(handler.status, 400)

    def test_session_and_stack_editor_inheritance(self):
        session = Handler(projects_api.PREFIX + 'project?' + urlencode({'session': '$3'}))
        projects_api.get(session, self.run, self.home)
        self.assertEqual(session.status, 200)
        self.assertNotIn('inherits', session.body)
        pid = areas.context('work')
        self.run.area = 'work'
        group = dict(self.group, kind='group', pid=pid)
        projects_api.get(session, self.run, self.home)
        self.assertEqual(session.body['inherits'], [group])
        stack = Handler(groups_api.PREFIX + 'context?' + urlencode({'session': '$3', 'group': 'gaaaaaaaa'}))
        groups_api.get(stack, self.run, self.home)
        self.assertEqual(stack.status, 200, stack.body)
        parent = {'kind': 'session', 'id': '$3', 'name': 'Work', 'pid': PID}
        self.assertEqual(stack.body['inherits'], [group, parent])
        self.run.area = '-'
        groups_api.get(stack, self.run, self.home)
        self.assertEqual(stack.body['inherits'], [parent])

    def test_post_dispatch_checks_auth_origin_and_header(self):
        def post(path, *, denied=False, **headers):
            handler = object.__new__(server.Handler)
            handler.path, handler.command = path, 'POST'
            handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test', 'X-Codex-Mobile': '1', **headers}
            handler.deny = mock.Mock(return_value=denied)
            handler.respond = mock.Mock()
            handler.do_POST()
            return handler

        with mock.patch.object(areas_api, 'post') as dispatch:
            for path in (areas_api.ASSIGN, areas_api.CONTEXT):
                post(path, denied=True)
                dispatch.assert_not_called()
                for headers in ({'Origin': 'http://other.test'}, {'X-Codex-Mobile': ''}):
                    handler = post(path, **headers)
                    self.assertEqual(handler.respond.call_args.args[0], 403)
                    dispatch.assert_not_called()
                handler = post(path)
                dispatch.assert_called_once_with(handler, lock=server.SEND_LOCK)
                dispatch.reset_mock()
        self.assertIn(areas_api.ASSIGN, server.TMUX_WRITES)

    def test_sessions_get_reports_raw_area(self):
        shells = ('work', '-', '', '../bad', 'missing')
        rows = [f'%{i}\t${i}\tname{i}\t0.0\t1\t{area}\t{self.home}\t\t\t\t\t\t\tadvisor'
                for i, area in enumerate(shells, 1)]
        def run(args, **kwargs):
            self.assertIn('#{@area}', args[-1])
            return subprocess.CompletedProcess(args, 0, '\n'.join(rows), '')

        with mock.patch.object(agents.pane_view, 'zoom_repair_all'), mock.patch.object(agents.procinfo, 'table', return_value={}), \
                mock.patch.object(agents, 'claude_registries', return_value=[]), mock.patch.object(agents, 'codex_database'), \
                mock.patch.object(agents, 'bind_codex'):
            entries = agents.discover({}, run)
        handler = object.__new__(server.Handler)
        handler.path, handler.headers, handler.command = '/mobile/api/sessions', {}, 'GET'
        handler.deny, handler.respond = mock.Mock(return_value=False), mock.Mock()
        with mock.patch.object(server, 'sessions', return_value=entries), \
                mock.patch.object(server, 'settings', return_value={'thread': None}), \
                mock.patch.object(server, 'LISTING_CACHE', {'generation': None}), \
                mock.patch.object(server.groups, 'all_groups', return_value={}), \
                mock.patch.object(server.auto_resume, 'notice', return_value={'failed': 0}), \
                mock.patch.object(server, 'shared_status', return_value={}), \
                mock.patch.object(server, 'timeline', return_value={}):
            handler.do_GET()
        status, body = handler.respond.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual([(entry['area'], entry['role']) for entry in json.loads(body)['sessions']],
                         [(area, 'advisor') for area in ('work', '-', '', '', 'missing')])

    def test_marks_and_launcher_add_the_same_suffix_only_with_context(self):
        pid = areas.context('work')
        area = dict(self.group, pid=pid)
        stack = {'pid': STACK, 'name': 'Docs'}
        started = f'{PID}:0+{STACK}:0'

        def run(args, **kwargs):
            self.assertIn('#{@area}', args[-1])
            row = f'$3\t{PID}\t%4\t{started}\tgaaaaaaaa\t{self.run.stack}\twork\n'
            return subprocess.CompletedProcess(args, 0, row, '')

        with mock.patch.dict(project_launch.os.environ, {'TMUX': '1', 'TMUX_PANE': '%4'}), \
                mock.patch.object(project_launch, '_tmux') as tmux:
            project_launch.record_revision(PID, stack, area)
            self.assertEqual(tmux.call_args.args[-1], started)
            self.assertEqual(projects.marks(run, self.home)['$3']['stale'], [])
            projects.set_instructions(pid, 'Group rule.', 0)
            self.assertEqual(projects.marks(run, self.home)['$3']['stale'], ['%4'])
            project_launch.record_revision(PID, stack, area)
            started += f'+a:{pid}:1'
            self.assertEqual(tmux.call_args.args[-1], started)
            self.assertEqual(projects.marks(run, self.home)['$3']['stale'], [])
            projects.set_instructions(pid, 'New group rule.', 1)
            self.assertEqual(projects.marks(run, self.home)['$3']['stale'], ['%4'])

    def test_launch_reads_area_and_renders_it_for_both_agents(self):
        pid = areas.context('work')
        projects.set_instructions(pid, 'Group rule.', 0)
        self.run.area = 'work'
        output = io.StringIO()
        resolve = areas.resolve
        with mock.patch.dict(project_launch.os.environ, {'TMUX': '1', 'TMUX_PANE': '%4', 'TETHER_CDP_URL': ''}), \
                mock.patch.object(project_launch, '_tmux', return_value=subprocess.CompletedProcess([], 0, '$3\n', '')), \
                mock.patch.object(areas, 'resolve', side_effect=lambda sid: resolve(sid, self.run)), \
                mock.patch.object(project_launch, 'current_group', return_value=None), \
                mock.patch.object(project_launch, 'codex_has_own_instructions', return_value=False), \
                mock.patch.object(project_launch, 'codex_folders', return_value=[]), \
                mock.patch('sys.stdin', io.StringIO('{}')), mock.patch('sys.stdout', output):
            area = project_launch.current_area()
            self.assertEqual(area, dict(self.group, pid=pid))
            claude = project_launch.claude_args(PID, [], area=area)
            self.assertIn(str(projects.bundle(pid)), json.loads(claude[1])['permissions']['additionalDirectories'])
            codex = project_launch.codex_args(PID, [], area=area)
            self.assertIn('Group rule.', codex[1])
            project_launch.hook(PID)
        self.assertIn('Group rule.', json.loads(output.getvalue())['hookSpecificOutput']['additionalContext'])

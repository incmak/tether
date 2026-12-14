"""Optimization state, API and launch arguments use only isolated paths."""
import unittest_isolated  # noqa: F401
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import audit
import codex_level
import optimizations as opts
import optimizations_metrics as metrics
import paths
import project_launch as launcher
import server


def request(body, *, size=None):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return SimpleNamespace(headers={'Content-Length': str(len(data) if size is None else size)},
                           rfile=io.BytesIO(data), respond=Mock())


def optimization(body, id):
    return next(opt for group in body['groups'] for opt in group['optimizations'] if opt['id'] == id)


class OptimizationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(paths, CONFIG=self.root / 'config', CACHE=self.root / 'cache',
                                         CODEX=self.root / 'codex'))
        self.enterContext(patch.dict(os.environ, CODEX_HOME='', TETHER_CDP_URL=''))
        self.audit = self.enterContext(patch.object(codex_level, '_record_setting', wraps=codex_level._record_setting))

    def get(self):
        handler = SimpleNamespace(respond=Mock())
        opts.get(handler)
        status, body = handler.respond.call_args.args
        self.assertEqual(status, 200)
        return body

    def post(self, target, on, id=None):
        handler = request({'target': target, 'id': id, 'on': on})
        opts.post(handler)
        status, body = handler.respond.call_args.args
        self.assertEqual(status, 200, body)
        return body

    def test_catalog_copy_and_frozen_field_names(self):
        fixture = json.loads((Path(__file__).parent / 'fixtures' / 'optimizations_state.json').read_text())
        body = self.get()
        self.assertEqual(set(body), set(fixture))
        self.assertEqual(body['measured_connectors'], fixture['measured_connectors'])
        for group, expected_group in zip(body['groups'], fixture['groups'], strict=True):
            self.assertEqual(set(group), set(expected_group))
            for key in ('id', 'name', 'about', 'switchable', 'credit'):
                self.assertEqual(group[key], expected_group[key], key)
            for opt, expected in zip(group['optimizations'], expected_group['optimizations'], strict=True):
                self.assertEqual(set(opt), set(expected))
                for key in ('id', 'name', 'description', 'summary', 'kind', 'source', 'default_on', 'settings_group',
                            'not_covered', 'takes_effect'):
                    self.assertEqual(opt[key], expected[key], (opt['id'], key))
                if opt['id'] != 'unplug-unused':
                    for item, expected_item in zip(opt['items'], expected['items'], strict=True):
                        self.assertEqual(set(item), set(expected_item))
                        for key in ('id', 'agent', 'mechanism', 'name', 'default_on'):
                            self.assertEqual(item[key], expected_item[key], (item['id'], key))
                for metric, expected_metric in zip(opt['metrics'], expected['metrics'], strict=True):
                    self.assertEqual(set(metric), set(expected_metric))
                    for key in ('id', 'label', 'better', 'kind', 'unit'):
                        self.assertEqual(metric[key], expected_metric[key], (metric['id'], key))
        self.assertEqual(optimization(body, 'unplug-unused')['note'], 'Tether has not listed the connectors yet.')

    def test_switch_precedence_and_explicit_choices(self):
        self.post('item', False, 'claude-trim')
        self.post('optimization', False, 'reuse-test-tabs')
        self.post('group', False, 'effort')
        body = self.post('master', False)
        state = opts.read_json(opts._state_file())
        self.assertEqual(state['groups'], {'effort': False})
        self.assertEqual(state['optimizations'], {'reuse-test-tabs': False})
        self.assertEqual(state['items'], {'claude-trim': False})
        self.assertEqual(len(state['changes']), 4)
        self.assertEqual(state['created'], state['changes'][0]['at'])
        self.assertEqual(stat.S_IMODE(opts._state_file().stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(opts._launch_file().stat().st_mode), 0o600)
        self.assertEqual(opts.read_json(opts._launch_file()), {
            'version': 1, 'claude': {'settings': {}, 'applied': []},
            'codex': {'config': [], 'effort_cap': None, 'plan_effort_cap': None, 'applied': []}})
        for group in body['groups']:
            for opt in group['optimizations']:
                if opt['kind'] in opts.SWITCHABLE:
                    self.assertFalse(opt['effective'])
                else:
                    self.assertTrue(opt['effective'])
                    self.assertIsNone(opt['switch'])
        self.assertFalse(opts.enabled('quiet-test-tabs'))
        self.assertFalse(opts.enabled(opts.AMBITION))
        body = self.post('master', True)
        self.assertTrue(opts.enabled('quiet-test-tabs'))
        self.assertFalse(opts.enabled('reuse-test-tabs'))
        self.assertFalse(opts.enabled(opts.AMBITION))
        self.assertFalse(optimization(body, 'effort-ceiling')['effective'])
        self.assertFalse(optimization(body, opts.AMBITION)['effective'])
        body = self.post('group', True, 'effort')
        self.assertTrue(opts.enabled(opts.AMBITION))
        self.assertTrue(opts.enabled(opts.SIMPLE_AND_RIGHT))
        body = self.post('optimization', False, opts.AMBITION)
        self.assertFalse(opts.enabled(opts.AMBITION))
        self.assertFalse(optimization(body, opts.AMBITION)['effective'])
        self.assertTrue(opts.enabled(opts.SIMPLE_AND_RIGHT))
        self.assertTrue(optimization(body, opts.SIMPLE_AND_RIGHT)['effective'])
        first, second = optimization(body, 'early-trim')['items']
        self.assertEqual((first['switch'], first['effective'], second['switch'], second['effective']),
                         (False, False, True, True))
        self.audit.assert_called_with('setting.optimizations', 'Agent optimizations', True, False)
        events = audit.query(limit=20)['entries']
        self.assertEqual(len(events), 7)
        self.assertTrue(all(event['kind'] == 'setting.optimizations' for event in events))

    def test_invalid_and_protected_requests_do_not_write(self):
        for body, size, expected in [
            ({'target': 'group', 'id': 'proof', 'on': False}, None, 'This one has no switch.'),
            ({'target': 'optimization', 'id': 'review-gate', 'on': False}, None, 'This one has no switch.'),
            ({'target': 'optimization', 'id': 'helper-calls', 'on': False}, None, 'This one has no switch.'),
            ({'target': 'optimization', 'id': 'model-by-job', 'on': False}, None, 'This one has no switch.'),
            ({'target': 'item', 'id': 'review-gate', 'on': False}, None, 'Unknown optimization choice.'),
            ({'target': 'group', 'id': 'other', 'on': False}, None, 'Unknown optimization choice.'),
            ({'target': 'master', 'on': 1}, None, 'Invalid request.'),
            ({'target': 'master', 'on': False}, 0, 'Invalid request.'),
            ({'target': 'master', 'on': False}, 4097, 'Invalid request.'),
            ({'target': 'master', 'on': False}, 'bad', 'Invalid request.'),
            (b'{', 1, 'Invalid request.'),
            (b'[' * 1500 + b']' * 1500, 3000, 'Invalid request.'),
            (b'{"target":"master","on":false}', 4096, 'Invalid request.'),
        ]:
            with self.subTest(body=body, size=size):
                handler = request(body, size=size)
                opts.post(handler)
                handler.respond.assert_called_once_with(400, {'error': expected})
        self.assertFalse(opts._state_file().exists())
        self.audit.assert_not_called()

    def test_corrupt_choices_restore_defaults_and_post_repairs_state(self):
        paths.CONFIG.mkdir()
        for damaged in ('{bad', '{"version": 9}', '{"version": 1, "groups": []}'):
            opts._state_file().write_text(damaged)
            self.assertTrue(opts.enabled('keep-helpers-open'))
            self.assertTrue(self.get()['master'])
        self.post('master', False)
        self.assertFalse(opts.enabled('keep-helpers-open'))
        self.assertFalse(opts.read_json(opts._state_file())['master'])
        with patch.object(opts, '_state', side_effect=OSError):
            self.assertTrue(opts.enabled('quiet-test-tabs'))

    def test_failed_state_save_restores_compiled_launch_and_returns_500(self):
        opts.compile_launch()
        previous = opts.read_json(opts._launch_file())
        state_before = opts.read_json(opts._state_file())  # the first compile records `created`
        replace = os.replace

        def fail_state(src, dst):
            if dst == opts._state_file():
                raise OSError('state is unavailable')
            replace(src, dst)

        handler = request({'target': 'master', 'on': False})
        with patch.object(os, 'replace', side_effect=fail_state):
            opts.post(handler)
        handler.respond.assert_called_once_with(500, {'error': 'Tether could not save the optimization choice.'})
        self.assertEqual(opts.read_json(opts._launch_file()), previous)
        self.assertEqual(opts.read_json(opts._state_file()), state_before)
        self.assertEqual(list(paths.CONFIG.glob('*.tmp')), [])
        self.audit.assert_not_called()

    def test_concurrent_posts_keep_each_choice_and_cap_history(self):
        state = opts._state()
        at = '2026-12-01T00:00:00Z'
        state.update(created=at, changes=[dict(at=at, target='group', id='tabs', on=True)] * 1000)
        opts.write_json(opts._state_file(), state)
        changes = (('group', 'effort'), ('optimization', 'reuse-test-tabs'), ('item', 'codex-trim'))
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda change: self.post(change[0], False, change[1]), changes))
        state = opts._state()
        self.assertEqual(len(state['changes']), 1000)
        self.assertEqual({(change['target'], change['id']) for change in state['changes'][-3:]}, set(changes))

    def test_since_only_moves_when_the_optimization_becomes_effective(self):
        self.post('master', False)
        self.post('group', False, 'context')
        self.post('master', True)
        body = self.post('group', True, 'context')
        since = opts._state()['changes'][-1]['at']
        self.assertEqual(optimization(body, 'early-trim')['since'], since)
        body = self.post('item', False, 'claude-trim')
        self.assertEqual(optimization(body, 'early-trim')['since'], since)
        body = self.post('optimization', True, 'early-trim')
        self.assertEqual(optimization(body, 'early-trim')['since'], since)
        body = self.post('master', False)
        self.assertFalse(optimization(body, 'early-trim')['effective'])
        self.assertEqual(optimization(body, 'early-trim')['since'], since)
        body = self.post('master', True)
        latest = opts._state()['changes'][-1]['at']
        self.assertEqual(optimization(body, 'early-trim')['since'], latest)

    def test_connector_choices_compile_and_report_launches(self):
        at = datetime.now(timezone.utc)
        name = 'plugin:demo:service'
        opts.write_json(metrics._cache('metrics.json'), {
            'inventory': {'claude': ['claude.ai Google Drive', name], 'codex': ['shadcn']},
            'usage': {'claude': {'plugin_demo_service': {'calls_30d': 7, 'sessions_30d': 3}}},
            'scanned_at': at.isoformat(), 'scan_error': None,
        })
        for agent, connector in [('claude', 'claude.ai Google Drive'), ('claude', name), ('codex', 'shadcn')]:
            self.post('item', True, f'connector:{agent}:{connector}')
        compiled = opts.read_json(opts._launch_file())
        self.assertEqual(compiled['claude']['settings']['deniedMcpServers'],
                         [{'serverName': 'claude.ai Google Drive'}, {'serverName': name}])
        self.assertIn(['mcp_servers.shadcn.enabled', False], compiled['codex']['config'])
        for days_ago, agent, applied in [
            (1, 'claude', [f'connector:claude:{name}', 'connector:claude:claude.ai Google Drive', 'claude-trim']),
            (2, 'codex', ['connector:codex:shadcn']),
            (3, 'codex', ['connector:codex:removed']),
            (8, 'codex', ['codex-trim']),
            (1, 'claude', []),  # master off or own --settings: logged, not counted (review round 1)
            (1, 'codex', []),
        ]:
            metrics.append_launch(dict(at=(at - timedelta(days=days_ago)).isoformat(), agent=agent, applied=applied))
        body = self.get()
        opt = optimization(body, 'unplug-unused')
        self.assertEqual(body['launches_7d'], {'claude': 1, 'codex': 2})
        self.assertEqual(opt['launches_7d'], 3)
        self.assertEqual(optimization(body, 'early-trim')['launches_7d'], 1)
        self.assertEqual(opt['items'][0]['measured_tokens'], 740)
        self.assertEqual(opt['items'][1]['usage'], {'calls_30d': 7, 'sessions_30d': 3})
        self.assertEqual(opt['items'][2]['usage'], {'calls_30d': 0, 'sessions_30d': 0})
        self.assertEqual(opt['metrics'], [])

    def test_real_handler_requires_signin_origin_and_header_before_write(self):
        for headers, denied, expected in [
            ({}, True, None),
            ({'Origin': 'http://wrong.example', 'X-Codex-Mobile': '1'}, False, 403),
            ({'Origin': 'http://localhost'}, False, 403),
            ({'Origin': 'http://localhost', 'X-Codex-Mobile': '1'}, False, 200),
        ]:
            handler = object.__new__(server.Handler)
            encoded = b'{"target":"master","on":false}'
            handler.path = opts.PATH
            handler.rfile = io.BytesIO(encoded)
            handler.headers = {'Host': 'localhost', 'Content-Length': str(len(encoded)), **headers}
            handler.deny = Mock(return_value=denied)
            handler.respond = Mock()
            handler.do_POST()
            self.assertEqual(handler.respond.call_args.args[0] if handler.respond.called else None, expected)
            self.assertEqual(opts._state_file().exists(), expected == 200)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(paths, CONFIG=self.root / 'config', CACHE=self.root / 'cache',
                                         CODEX=self.root / 'codex'))
        self.enterContext(patch.dict(os.environ, CODEX_HOME='', TETHER_CDP_URL='', TMUX='',
                                     TMUX_PANE=''))
        self.enterContext(patch('projects.bundle', return_value=self.root / 'bundle'))
        self.enterContext(patch('projects.render', return_value='Project'))
        self.enterContext(patch('autonomy.codex_standing_rules', return_value='Rules'))
        self.enterContext(patch.object(launcher, 'codex_folders', return_value=['--add-dir', '/project']))
        self.instruction = self.enterContext(patch.object(launcher, '_instruction_config', return_value={}))
        self.advisor = self.enterContext(patch.object(launcher, 'advisor_settings',
                                                     return_value={'advisorModel': 'advisor'}))
        self.pid = 'abcdef123456'
        paths.CODEX.mkdir()

    def config(self, content):
        paths.codex_mcp_path().write_text(content)

    def test_master_off_or_missing_compiled_matches_pre_optimization_arguments(self):
        hook = f'{shlex.quote(sys.executable)} {shlex.quote(str(Path(launcher.__file__).resolve()))} hook {self.pid}'
        settings = {'hooks': {'SessionStart': [{'matcher': 'startup|resume|clear|compact',
                                                'hooks': [{'type': 'command', 'command': hook, 'timeout': 10}]}]},
                    'permissions': {'additionalDirectories': [str(self.root / 'bundle')]},
                    'advisorModel': 'advisor'}
        project = ['-c', r'developer_instructions="Project\n\nRules"', '--add-dir', '/project']
        general = ['-c', 'developer_instructions="Rules"']
        claude_cases = [(['--resume', 'thread'], True), (['--fork-session', 'prompt'], True),
                        (['--autocompact=300k', 'prompt'], True), (['--settings', '{}'], False),
                        (['-p', 'prompt'], False), (['mcp', 'list'], False)]
        codex_cases = [(self.pid, ['resume', 'thread'], [*project, 'resume', 'thread']),
                       (self.pid, ['fork', '--last'], [*project, 'fork', '--last']),
                       (self.pid, ['-p', 'small', 'prompt'], [*project, '-p', 'small', 'prompt']),
                       (None, ['-pother', 'prompt'], [*general, '-pother', 'prompt']),
                       (None, ['--', 'exec'], [*general, '--', 'exec']),
                       (self.pid, ['resume', '--config=developer_instructions="Own"'],
                        ['--add-dir', '/project', 'resume', r'--config=developer_instructions="Own\n\nProject\n\nRules"']),
                       (self.pid, ['-c', 'developer_instructions=10'], ['--add-dir', '/project', '-c',
                                                                        'developer_instructions=10']),
                       (self.pid, ['exec', 'prompt'], ['exec', 'prompt']),
                       (None, ['mcp', 'list'], ['mcp', 'list'])]
        for off in (False, True):
            with self.subTest(master_off=off):
                if off:
                    with patch.object(codex_level, '_record_setting'):
                        opts.post(request({'target': 'master', 'on': False}))
                for args, interactive in claude_cases:
                    plain = ['--settings', json.dumps({'advisorModel': 'advisor'}), *args] if interactive else args
                    project_args = ['--settings', json.dumps(settings), *args] if interactive else args
                    self.assertEqual(launcher.claude_args(self.pid, args), project_args)
                    self.assertEqual(launcher.claude_plain_args(args), plain)
                for pid, args, expected in codex_cases:
                    self.assertEqual(launcher.codex_args(pid, args), expected)

    def test_claude_merges_settings_and_explicit_autocompact_takes_precedence(self):
        opts.compile_launch()
        # B1268: no hard effort cap. A start without --effort begins at the default; its own --effort wins.
        for args, cap, effort in [(['--effort', 'xhigh', '--autocompact=300k'], None, None),
                                  (['--effort=max', 'prompt'], 200000, None),
                                  (['--', '--autocompact', '--effort', 'max'], 200000, opts.DEFAULT_EFFORT)]:
            project = json.loads(launcher.claude_args(self.pid, args)[1])
            global_settings = json.loads(launcher.claude_plain_args(args)[1])
            for settings in (project, global_settings):
                self.assertEqual(settings['advisorModel'], 'advisor')
                self.assertEqual(settings.get('autoCompactWindow'), cap)
                self.assertEqual(settings.get('effortLevel'), effort)
                self.assertNotIn('maxEffortLevel', settings)
            self.assertIn('hooks', project)
            self.assertIn('permissions', project)
        with patch.object(opts, 'optimization_args', return_value=({'permissions': None, 'advisorModel': 'wrong'}, [])):
            project = json.loads(launcher.claude_args(self.pid, [])[1])
            self.assertIsInstance(project['permissions'], dict)
            self.assertEqual(project['advisorModel'], 'advisor')
        # Each start records what Tether set: no effort row when the start named its own effort.
        self.assertEqual([row['applied'] for row in metrics.recent_launches(datetime.now(timezone.utc))],
                         [[], [], ['claude-trim'], ['claude-trim'], ['claude-trim', 'claude-effort-cap'],
                          ['claude-trim', 'claude-effort-cap'], []])

    def test_codex_lowers_config_effort_and_keeps_cli_effort_on_every_interactive_path(self):
        self.config('model_reasoning_effort = "max"\nplan_mode_reasoning_effort = "ultra"\n')
        # Codex 0.172.0 reads -p NAME from $CODEX_HOME/NAME.config.toml, not from [profiles.NAME].
        (paths.codex_mcp_path().parent / 'small.config.toml').write_text('model_reasoning_effort = "medium"\n')
        opts.compile_launch()
        # B1268: an effort on the command line is the start's own choice and passes, also xhigh and max.
        cases = [
            (None, ['-p', 'small', 'prompt'],
             ['-c', 'plan_mode_reasoning_effort="medium"', '-c', 'developer_instructions="Rules"', '-p', 'small',
              'prompt']),
            (self.pid, ['resume', '--config=model_reasoning_effort="low"', '-cmodel_reasoning_effort=xhigh',
                        '--config', 'plan_mode_reasoning_effort=max'],
             ['-c', r'developer_instructions="Project\n\nRules"', '--add-dir', '/project',
              'resume', '--config=model_reasoning_effort="low"', '-cmodel_reasoning_effort=xhigh',
              '--config', 'plan_mode_reasoning_effort=max']),
            (self.pid, ['-c', 'developer_instructions=3'],
             ['-c', 'model_reasoning_effort="medium"', '-c', 'plan_mode_reasoning_effort="medium"',
              '--add-dir', '/project', '-c', 'developer_instructions=3']),
        ]
        for pid, args, tail in cases:
            with self.subTest(args=args):
                self.assertEqual(launcher.codex_args(pid, args),
                                 ['-c', 'model_auto_compact_token_limit=200000', *tail])
        self.instruction.return_value = None
        self.assertEqual(launcher.codex_args(None, ['fork', '--last']),
                         ['-c', 'model_auto_compact_token_limit=200000', '-c', 'model_reasoning_effort="medium"',
                          '-c', 'plan_mode_reasoning_effort="medium"', 'fork', '--last'])
        self.assertEqual(launcher.codex_args(None, ['exec', 'prompt']), ['exec', 'prompt'])
        rows = metrics.recent_launches(datetime.now(timezone.utc))
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]['applied'], ['codex-trim', 'codex-plan-effort-cap'])
        self.assertEqual(rows[1]['applied'], ['codex-trim'])
        self.assertEqual(rows[-1]['applied'], ['codex-trim', 'codex-effort-cap', 'codex-plan-effort-cap'])

    def test_first_compile_records_created_so_defaults_have_a_baseline(self):
        # Review B1184 round 1: with no POST, `since` stayed null and every metric said no-baseline.
        opts._state_file().unlink(missing_ok=True)
        opts.compile_launch()
        created = opts._state()['created']
        self.assertTrue(opts.parse_time(created))
        opts.compile_launch()
        self.assertEqual(opts._state()['created'], created)

    def test_codex_profile_file_decides_the_effort_cap(self):
        home = paths.codex_mcp_path().parent
        self.instruction.return_value = None
        opts.compile_launch()
        # Review B1184 round 1, probe a: a low profile under an xhigh config stays low.
        self.config('model_reasoning_effort = "xhigh"\n')
        (home / 'foundry.config.toml').write_text('model_reasoning_effort = "low"\n')
        self.assertNotIn('model_reasoning_effort=', ' '.join(launcher.codex_args(None, ['-p', 'foundry'])))
        # Probe b: an xhigh profile under a medium config starts at the default.
        self.config('model_reasoning_effort = "medium"\n')
        (home / 'foundry.config.toml').write_text('model_reasoning_effort = "xhigh"\n')
        self.assertIn('model_reasoning_effort="medium"', launcher.codex_args(None, ['-p', 'foundry']))
        # B1268: a high config.toml (Mak's) starts at medium; a start that names xhigh keeps it.
        self.config('model_reasoning_effort = "high"\n')
        self.assertIn('model_reasoning_effort="medium"', launcher.codex_args(None, []))
        explicit = launcher.codex_args(None, ['-c', 'model_reasoning_effort=xhigh'])
        self.assertIn('model_reasoning_effort=xhigh', explicit)
        self.assertNotIn('model_reasoning_effort="medium"', explicit)

    def test_codex_connector_off_only_for_a_server_the_launch_defines(self):
        # Review B1184 round 1: Codex 0.172.0 stops at start on mcp_servers.NAME.enabled=false for an unknown NAME.
        home = paths.codex_mcp_path().parent
        self.instruction.return_value = None
        metrics.write_json(metrics._cache('metrics.json'), {'inventory': {'codex': ['shadcn', 'gone', 'profiled']}})
        opts.write_json(opts._state_file(), dict(version=opts.VERSION, created=opts.iso_now(), changes=[], groups={},
                                                 optimizations={}, items={f'connector:codex:{name}': True
                                                                          for name in ('shadcn', 'gone', 'profiled')}))
        opts.compile_launch()
        self.config('[mcp_servers.shadcn]\ncommand = "true"\n')
        (home / 'p.config.toml').write_text('[mcp_servers.profiled]\ncommand = "true"\n')
        plain = ' '.join(launcher.codex_args(None, []))
        self.assertIn('mcp_servers.shadcn.enabled=false', plain)
        self.assertNotIn('mcp_servers.gone', plain)
        self.assertNotIn('mcp_servers.profiled', plain)
        self.assertIn('mcp_servers.profiled.enabled=false', ' '.join(launcher.codex_args(None, ['-p', 'p'])))
        self.assertNotIn('mcp_servers', ' '.join(launcher.codex_args(None, ['--ignore-user-config'])))

    def test_unreadable_codex_config_leaves_cli_effort_and_trim_in_place(self):
        self.config('not valid TOML')
        opts.compile_launch()
        self.instruction.return_value = None
        self.assertEqual(launcher.codex_args(None, ['--config', 'plan_mode_reasoning_effort=ultra']),
                         ['-c', 'model_auto_compact_token_limit=200000', '--config',
                          'plan_mode_reasoning_effort=ultra'])

    def test_optimization_failure_does_not_discard_existing_launch_context(self):
        for broken in (None, {'version': 7}, {'version': 1, 'claude': {'settings': ['bad']}, 'codex': {}}):
            if broken is not None:
                opts.write_json(opts._launch_file(), broken)
            self.assertIsNone(opts.optimization_args('claude', []))
            self.assertIsNone(opts.optimization_args('codex', []))
        with patch.object(opts, 'optimization_args', side_effect=OSError):
            self.assertEqual(launcher.codex_args(None, []), ['-c', 'developer_instructions="Rules"'])
            self.assertEqual(json.loads(launcher.claude_plain_args([])[1]), {'advisorModel': 'advisor'})
            self.assertIn('hooks', json.loads(launcher.claude_args(self.pid, [])[1]))

"""Resource detail and action contracts, backed by fake cgroup and proc files."""
import unittest_isolated  # noqa: F401
import errno
import io
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import host_stats
import server

GIB = 1024**3
MIB = 1024**2
READ_KILLS = host_stats.recent_kills


class ResourceTree(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root, self.proc = base / 'cgroup', base / 'proc'
        self.now = 10
        self.sampler = host_stats.Sampler(self.root, self.proc, clock=lambda: self.now)
        self.enterContext(patch.object(host_stats, 'SAMPLER', self.sampler))
        self.env = self.enterContext(patch.dict(host_stats.os.environ, TETHER_RESOURCES='1',
                                               TETHER_RESOURCE_ACTIONS='1'))
        self.enterContext(patch.object(host_stats, 'glances', return_value={'glances': True}))
        self.kills = self.enterContext(patch.object(host_stats, 'recent_kills', return_value=None))
        self.enterContext(patch.object(host_stats.os, 'getuid', return_value=1234))
        self.enterContext(patch.object(host_stats.os, 'getpid', return_value=8000))
        self.enterContext(patch.object(host_stats.os, 'sysconf',
                                       side_effect={'SC_PAGE_SIZE': 4096, 'SC_CLK_TCK': 100}.__getitem__))
        self.enterContext(patch.object(host_stats.pwd, 'getpwuid',
                                       side_effect=lambda uid: Mock(pw_name=f'user{uid}')))
        self.which = self.enterContext(patch.object(host_stats.shutil, 'which',
                                                   side_effect=lambda name: f'/bin/{name}'))
        self.run = self.enterContext(patch.object(subprocess, 'run', return_value=Mock(returncode=0,
                                                                                    stdout='', stderr='')))
        self.write(self.root / 'cgroup.controllers', 'memory cpu pids')
        self.write(self.proc / 'meminfo', f'MemTotal: {16 * GIB // 1024 + 1} kB')
        self.write(self.proc / 'stat', 'cpu 10 0 10 80 0 0 0 0\nbtime 1700000000')

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def group(self, name, *, current=900 * MIB, cache=300 * MIB, inactive=200 * MIB, limit=GIB,
              usage=1000000, pids=4):
        path = self.root / name
        files = {'memory.current': current, 'memory.stat': f'file {cache}\ninactive_file {inactive}',
                 'memory.max': limit, 'cpu.stat': f'usage_usec {usage}', 'pids.current': pids}
        for key, value in files.items():
            self.write(path / key, str(value))
        return path

    def process(self, pid, group, *, comm='worker', argv=b'tool\0--work\0', uid=1234, nspid=None,
                parent=10, flags=0, start=250, ticks=12, rss=MIB, state='S'):
        path = self.proc / str(pid)
        rest = ['0'] * 20
        for index, value in {0: state, 1: parent, 6: flags, 11: ticks, 12: 8, 19: start}.items():
            rest[index] = str(value)
        self.write(path / 'stat', f'{pid} ({comm}) ' + ' '.join(rest))
        (path / 'cmdline').write_bytes(argv)
        self.write(path / 'status', f'Uid:\t{uid}\t{uid}\t{uid}\t{uid}\nNSpid:\t{nspid or pid}')
        self.write(path / 'cgroup', '0::/' + group)
        self.write(path / 'statm', f'100 {rss // 4096} 0 0 0 0 0')
        return path

    def group_map(self):
        return {group['id']: group for group in self.sampler.payload()['groups']}

    def handler(self, suffix, body=b''):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/host-stats/' + suffix
        handler.headers = {'Content-Length': str(len(body)), 'Host': 'localhost', 'Origin': 'http://localhost',
                           'X-Codex-Mobile': '1'}
        handler.client_address = ('127.0.0.1', 1234)
        handler.rfile = io.BytesIO(body)
        handler.respond = Mock()
        handler.deny = Mock(return_value=False)
        return handler


class ResourceDetailTests(ResourceTree):
    def test_metrics_categories_and_system_excludes_docker(self):
        guest = self.group('lxc.payload.worker')
        self.write(guest / 'memory.events', 'max 34\noom 3\noom_kill 2')
        self.write(guest / 'memory.pressure', 'some avg10=1.01 avg60=2.02 avg300=0.00 total=5\n'
                                            'full avg10=0.50 avg60=0.00 avg300=0.00 total=1')
        self.group('user.slice/user-1234.slice')
        self.group('user.slice/user-4321.slice')
        self.group('system.slice', pids=10)
        self.group('init.scope', current=20 * MIB, inactive=0, pids=1)
        self.group('system.slice/docker-abcdef0123456789.scope', current=300 * MIB, inactive=100 * MIB,
                   pids=2)
        self.process(50, 'system.slice/docker-abcdef0123456789.scope/child')
        self.process(51, 'system.slice/other.service')
        self.process(52, 'init.scope')
        groups = self.group_map()
        self.assertEqual({key: group['category'] for key, group in groups.items()},
                         {'lxc:worker': 'guests', 'user:user1234': 'me', 'user:user4321': 'users',
                          'docker:abcdef012345': 'docker', 'system:system': 'system'})
        item = groups['lxc:worker']
        self.assertEqual([item[key] for key in ('mem_bytes', 'mem_current', 'cache_bytes', 'reclaimable',
                                               'oom_kills', 'mem_max_events')],
                         [700 * MIB, 900 * MIB, 300 * MIB, 200 * MIB, 2, 34])
        self.assertEqual(item['pressure'], {'some10': 1.01, 'some60': 2.02, 'full10': .50})
        self.assertIsNone(groups['system:system']['pressure'])
        self.assertEqual(groups['system:system']['mem_bytes'], 520 * MIB)
        self.assertEqual(groups['system:system']['pids'], 9)
        self.assertEqual({p['pid'] for p in host_stats.group_detail('system:system')['processes']}, {51, 52})
        self.assertEqual([p['pid'] for p in host_stats.group_detail('docker:abcdef012345')['processes']], [50])
        self.now += 5
        for group, ticks in [('system.slice', 5000000), ('init.scope', 1500000),
                             ('system.slice/docker-abcdef0123456789.scope', 3000000)]:
            self.write(self.root / group / 'cpu.stat', f'usage_usec {ticks}')
        self.assertEqual(self.group_map()['system:system']['cpu_pct'], 50)
        self.assertTrue(self.sampler.payload()['btop'])
        self.assertTrue(self.sampler.payload()['glances'])

    def test_recent_kills_come_from_the_kernel_log(self):
        guest = self.group('lxc.payload.worker')
        self.write(guest / 'memory.events', 'oom_kill 9')
        self.group('system.slice')
        self.group('system.slice/docker-abcdef0123456789.scope')
        line = '{} host kernel: oom-kill:constraint=CONSTRAINT_MEMCG,oom_memcg=/x,task_memcg={},task=tool,pid=4,uid=0'
        log = '\n'.join(line.format(*item) for item in [
            ('100.5', '/lxc.payload.worker/system.slice'), ('200.5', '/lxc.payload.worker'),
            ('300.5', '/system.slice/docker-abcdef0123456789.scope'), ('400.5', '/lxc.payload.worker-2')])
        self.kills.side_effect = READ_KILLS
        self.run.return_value = Mock(returncode=0, stdout=log, stderr='')
        groups = self.group_map()
        self.assertEqual(groups['lxc:worker']['oom_recent'], {'count': 2, 'last_at': 200.5})
        self.assertEqual(groups['lxc:worker']['oom_kills'], 9)
        self.assertEqual(groups['docker:abcdef012345']['oom_recent']['count'], 1)
        self.assertEqual(groups['system:system']['oom_recent'], {'count': 0, 'last_at': None})
        # No match and no access both end with 1. Only the second leaves the count unknown.
        for stderr, expected in [('', {'count': 0, 'last_at': None}), ('Hint: You are currently not seeing …', None)]:
            self.now += host_stats.KILLS_CACHE_SECONDS
            self.run.return_value = Mock(returncode=1, stdout='', stderr=stderr)
            self.assertEqual(self.group_map()['lxc:worker']['oom_recent'], expected)

    def test_first_sample_after_a_break_measures_cpu_now(self):
        guest = self.group('lxc.payload.worker', usage=0)
        sampler = host_stats.BackgroundSampler(self.root, self.proc, clock=lambda: self.now)

        def busy_second(seconds):
            self.now += seconds
            used = int(host_stats.read(guest / 'cpu.stat').split()[1])
            self.write(guest / 'cpu.stat', f'usage_usec {used + 500000}')
            total = [int(value) for value in host_stats.read(self.proc / 'stat').split()[1:5]]
            self.write(self.proc / 'stat', f'cpu {total[0] + 50} 0 {total[2]} {total[3] + 50} 0 0 0 0\nbtime 1700000000')

        with patch.object(host_stats.time, 'sleep', side_effect=busy_second) as sleep:
            for calls in (1, 2):  # the first sample ever, then one after hours without a reader
                sampler._baseline()
                sample = host_stats.Sampler.snapshot(sampler).payload
                self.assertEqual((sample['host']['cpu_pct'], sample['groups'][0]['cpu_pct']), (50, 50))
                sampler._baseline()
                self.assertEqual(sleep.call_count, calls)
                self.now += 3 * 3600

    def test_process_snapshot_cache_pid_reuse_duplicates_and_guest_details(self):
        self.group('lxc.payload.worker', current=3 * GIB, inactive=GIB)
        settings = dict(group='lxc.payload.worker/service', rss=600 * MIB)
        for pid in (50, 51, 52):
            self.process(pid, **settings, nspid=f'{pid} {pid + 10} 2', comm='tool ) ()')
        for pid in (54, 55, 56, 57, 58, 59):
            self.process(pid, **settings, argv=b'tool\0' + b'x' * 405 + str(pid % 3).encode() + b'\0')
        self.process(53, **settings, flags=0x00200000)
        self.process(60, **settings, argv=b'', parent=2)

        def enrich(argv, **kwargs):
            self.assertFalse(self.sampler.lock.locked())
            self.assertEqual(argv[:6], ['incus', 'exec', 'worker', '--', 'sh', '-c'])
            self.assertEqual(kwargs['timeout'], 3)
            return Mock(returncode=0, stdout=b'60\troot\t/work\x007\tother\t/bad\x00')

        self.run.side_effect = enrich
        detail = host_stats.group_detail('lxc:worker')
        self.assertEqual(detail['limit_bounds'], {'min': 3 * GIB, 'max': 16 * GIB, 'step': GIB})
        self.assertEqual(detail['duplicates'], [{'cmd': 'tool --work', 'count': 3, 'rss_bytes': 1800 * MIB}])
        items = {p['pid']: p for p in detail['processes']}
        self.assertEqual(set(items), {50, 51, 52, 54, 55, 56, 57, 58, 59})
        self.assertEqual(items[50], dict(pid=50, guest_pid=60, start=250, user='root', cmd='tool --work',
                                        comm='tool ) ()', cwd='/work', started_at=1700000002.5,
                                        rss_bytes=600 * MIB, cpu_pct=None, can_stop=True, why_not=None))
        self.assertIsNone(items[51]['user'])
        self.assertEqual(len(items[54]['cmd']), 400)
        self.process(50, **settings, start=251, ticks=912)
        self.process(51, **settings, ticks=112)
        self.now += 4
        self.assertEqual(host_stats.group_detail('lxc:worker'), detail)
        self.run.assert_called_once()
        self.now += 1
        refreshed = host_stats.group_detail('lxc:worker')
        self.assertEqual(refreshed['cpu_top'][0]['pid'], 51)
        self.assertEqual(refreshed['cpu_top'][0]['cpu_pct'], 20)
        self.assertIsNone(next(p['cpu_pct'] for p in refreshed['processes'] if p['pid'] == 50))

    def test_own_process_metadata_top_limits_and_group_path_boundary(self):
        group = 'user.slice/user-1234.slice'
        self.group(group)
        for pid in range(50, 80):
            self.process(pid, group, rss=pid * MIB)
        self.process(99, group + '-other', rss=5 * GIB)
        (self.proc / '79' / 'cwd').symlink_to('/work')
        detail = host_stats.group_detail('user:user1234')
        self.assertEqual([p['pid'] for p in detail['processes']], list(range(79, 54, -1)))
        self.assertEqual(len(detail['cpu_top']), 10)
        first, second = detail['processes'][:2]
        self.assertEqual((first['user'], first['cwd'], first['guest_pid']), ('user1234', '/work', None))
        self.assertIsNone(second['cwd'])
        self.assertIsNone(detail['limit_bounds'])

    def test_duplicates_include_only_top_three_commands_by_total_rss(self):
        group = 'lxc.payload.worker'
        self.group(group)
        for command, rss in enumerate((800, 1000, 900, 1100, 600)):
            for copy in range(3):
                self.process(50 + command * 3 + copy, group, rss=rss * MIB, argv=f'job-{command}\0'.encode())
        self.assertEqual(self.group_map()['lxc:worker']['duplicates'],
                         [{'cmd': 'job-3', 'count': 3, 'rss_bytes': 3300 * MIB},
                          {'cmd': 'job-1', 'count': 3, 'rss_bytes': 3000 * MIB},
                          {'cmd': 'job-2', 'count': 3, 'rss_bytes': 2700 * MIB}])

    def test_many_light_copies_are_not_duplicates(self):
        # Live host: 106 agent CLIs with one command line at about 100 MB each are normal, not a warning.
        group = 'lxc.payload.worker'
        self.group(group)
        for copy in range(30):
            self.process(100 + copy, group, rss=100 * MIB, argv=b'agent\0')
        for copy in range(3):
            self.process(200 + copy, group, rss=511 * MIB, argv=b'check\0')
        self.assertEqual(self.group_map()['lxc:worker']['duplicates'], [])

    def test_exclusive_system_counters_clamp_at_zero(self):
        self.group('system.slice', current=300 * MIB, inactive=100 * MIB, pids=1)
        self.group('system.slice/docker-a0123456789bcdef.scope', pids=2)
        system = self.group_map()['system:system']
        self.assertEqual((system['mem_bytes'], system['pids']), (0, 0))
        self.now += 5
        self.write(self.root / 'system.slice/docker-a0123456789bcdef.scope/cpu.stat', 'usage_usec 5000000')
        self.assertEqual(self.group_map()['system:system']['cpu_pct'], 0)

    def test_detail_route_auth_off_and_unknown(self):
        self.group('lxc.payload.worker')
        handler = self.handler('group?id=lxc%3Aworker')
        handler.deny.return_value = True
        handler.do_GET()
        handler.respond.assert_not_called()
        handler.deny.return_value = False
        handler.do_GET()
        self.assertEqual(handler.respond.call_args.args[0], 200)
        self.assertEqual(handler.respond.call_args.args[1]['id'], 'lxc:worker')
        handler.path = '/mobile/api/host-stats/group?id=lxc:missing'
        handler.do_GET()
        handler.respond.assert_called_with(404, {'error': 'Unknown resource group.'})
        self.env['TETHER_RESOURCES'] = '0'
        handler.do_GET()
        handler.respond.assert_called_with(404, {'error': 'Host resources are disabled.'})


class ResourceActionTests(ResourceTree):
    def setUp(self):
        import host_actions

        super().setUp()
        self.actions = host_actions
        self.me = 'user.slice/user-1234.slice'
        self.mine = self.group(self.me)
        self.guest = self.group('lxc.payload.worker')
        self.audit = self.enterContext(patch('audit.record'))
        self.send = self.enterContext(patch.object(signal, 'pidfd_send_signal', create=True))
        self.open_pid = self.enterContext(patch.object(host_stats.os, 'pidfd_open', create=True))
        self.open_pid.side_effect = self.fake_pidfd
        self.enterContext(patch('host_actions.time.sleep'))

    def fake_pidfd(self, _pid):
        self.pidfd = os.open(os.devnull, os.O_RDONLY)
        return self.pidfd

    def perform(self, group_id='user:user1234', action='stop', **params):
        return self.actions.perform(dict(id=group_id, action=action, **params), self.sampler)

    def error(self, status, group_id='user:user1234', action='stop', **params):
        with self.assertRaises(self.actions.ActionError) as caught:
            self.perform(group_id, action, **params)
        self.assertEqual(caught.exception.status, status)
        return str(caught.exception)

    def test_action_flags_and_thresholds(self):
        self.group('user.slice/user-4321.slice')
        self.group('lxc.payload.unlimited', limit='max')
        self.group('lxc.payload.low-file', cache=256 * MIB - 1)
        self.group('lxc.payload.low-current', current=4 * GIB // 5)
        self.group('lxc.payload.at-threshold', limit=1000 * MIB, current=800 * MIB, cache=256 * MIB)
        groups = self.group_map()
        self.assertEqual(groups['lxc:worker']['actions'], dict(stop=True, limit=True, reclaim=True))
        self.assertEqual(groups['user:user1234']['actions'], dict(stop=True, limit=False, reclaim=True))
        self.assertFalse(any(groups['user:user4321']['actions'].values()))
        for group in ('unlimited', 'low-file', 'low-current'):
            self.assertFalse(groups[f'lxc:{group}']['actions']['reclaim'])
        self.assertTrue(groups['lxc:at-threshold']['actions']['reclaim'])
        self.which.side_effect = lambda name: None
        self.now += 5
        self.assertFalse(any(self.group_map()['lxc:worker']['actions'].values()))
        self.env['TETHER_RESOURCE_ACTIONS'] = '0'
        self.assertFalse(self.sampler.payload()['actions'])
        self.assertFalse(any(self.group_map()['user:user1234']['actions'].values()))
        self.assertEqual(self.error(403), 'Resource actions are off. Set TETHER_RESOURCE_ACTIONS=1.')

    def test_stop_reports_a_zombie_as_stopped(self):
        # Live probe: after TERM the process stays a zombie until its parent collects it. It has ended.
        self.process(50, self.me)
        self.sampler.payload()
        self.send.side_effect = lambda *_: self.process(50, self.me, state='Z')
        self.assertEqual(self.perform(pid=50, start=250, signal='TERM'), dict(ok=True, alive=False))

    def test_stop_host_uses_pidfd_and_rechecks_identity_after_open(self):
        self.process(50, self.me)
        first = self.sampler.payload()
        self.assertEqual(self.perform(pid=50, start=250, signal='TERM'), dict(ok=True, alive=True))
        self.open_pid.assert_called_once_with(50)
        self.send.assert_called_once_with(self.pidfd, signal.SIGTERM)
        with self.assertRaises(OSError):
            os.fstat(self.pidfd)
        self.assertIsNot(self.sampler.payload(), first)
        self.audit.assert_called_once()
        self.assertEqual({key: self.audit.call_args.kwargs[key] for key in ('status', 'group_id', 'action', 'pid', 'guest_pid', 'comm', 'signal')},
                         dict(status=200, group_id='user:user1234', action='stop', pid=50, guest_pid=None, comm='worker', signal='TERM'))
        self.assertNotIn('cmd', self.audit.call_args.kwargs)
        self.send.reset_mock()

        def reuse(pid):
            self.process(pid, self.me, start=251)
            return self.fake_pidfd(pid)

        self.open_pid.side_effect = reuse
        self.assertEqual(self.error(409, pid=50, start=250, signal='KILL'),
                         'The process ended or changed. Refresh and try again.')
        self.send.assert_not_called()

        def move(pid):
            self.process(pid, self.me + '-other', start=251)
            return self.fake_pidfd(pid)

        self.open_pid.side_effect = move
        self.error(409, pid=50, start=251, signal='TERM')
        self.send.assert_not_called()

    def test_stop_refuses_unrelated_and_protected_processes(self):
        self.process(8000, self.me, parent=50)
        self.process(50, self.me, parent=51)
        self.process(51, self.me)
        fixtures = {52: {'comm': 'tmux: server'}, 53: {'comm': 'systemd', 'argv': b'/lib/systemd/systemd\0--user\0'},
                    54: {'nspid': '54 1'}, 55: {'flags': 0x00200000}, 56: {'uid': 4321},
                    57: {'argv': b'', 'parent': 2}}
        for pid, options in fixtures.items():
            self.process(pid, self.me, **options)
        self.process(58, self.me + '-different')
        for pid in (8000, 50, 51, *fixtures, 58, 999):
            with self.subTest(pid=pid):
                self.error(409, pid=pid, start=250, signal='TERM')
        self.open_pid.assert_not_called()
        self.send.assert_not_called()

    def test_guest_stop_uses_guest_level_pid_and_handles_mismatch(self):
        self.process(50, 'lxc.payload.worker/child', nspid='50 60 5')
        self.process(51, 'lxc.payload.worker/child', nspid='51 61 1')
        self.process(52, 'lxc.payload.worker/child', nspid='52 1 7')
        for pid in (51, 52):
            self.assertIn('Guest init', self.error(409, 'lxc:worker', pid=pid, start=250, signal='TERM'))
        self.run.assert_not_called()
        self.assertEqual(self.perform('lxc:worker', pid=50, start=250, signal='KILL'), dict(ok=True, alive=True))
        args = self.run.call_args.args[0]
        self.assertEqual(args[:6], ['incus', 'exec', 'worker', '--', 'sh', '-c'])
        self.assertEqual(args[7:], ['sh', '60', '250', 'KILL'])
        self.run.return_value = Mock(returncode=3, stdout='', stderr='')
        self.error(409, 'lxc:worker', pid=50, start=250, signal='TERM')
        self.open_pid.assert_not_called()

    def test_limit_uses_current_working_set_and_returns_kernel_limit(self):
        self.sampler.payload()
        self.write(self.guest / 'memory.current', str(2 * GIB))
        self.assertIn('below what the guest uses now', self.error(409, 'lxc:worker', 'limit', limit_bytes=2 * GIB))
        self.assertIn('below what the guest uses now', self.error(409, 'lxc:worker', 'limit', limit_bytes=0))
        self.error(400, 'lxc:worker', 'limit', limit_bytes=3 * GIB + 1)
        self.error(400, 'lxc:worker', 'limit', limit_bytes=17 * GIB)
        self.run.assert_not_called()

        def set_limit(argv, **kwargs):
            self.assertFalse(self.sampler.lock.locked())
            self.assertEqual(argv, ['incus', 'config', 'set', 'worker', 'limits.memory=3GiB'])
            self.assertEqual(kwargs['timeout'], 15)
            self.write(self.guest / 'memory.max', str(3 * GIB))
            return Mock(returncode=0, stdout='', stderr='')

        self.run.side_effect = set_limit
        self.assertEqual(self.perform('lxc:worker', 'limit', limit_bytes=3 * GIB),
                         {'ok': True, 'mem_limit': 3 * GIB})
        self.assertEqual(self.audit.call_args.kwargs['limit_bytes'], 3 * GIB)
        self.assertEqual(self.audit.call_args.kwargs['status'], 200)

    def test_reclaim_writes_only_to_service_and_accepts_partial_eagain(self):
        knob = self.mine / 'user@1234.service' / 'memory.reclaim'
        self.write(knob, '')
        original_write = Path.write_text

        def partial(path, content, *args, **kwargs):
            self.assertEqual(path, knob)
            self.assertEqual(content, f'{300 * MIB} swappiness=0')
            original_write(self.mine / 'memory.stat', f'file {50 * MIB}\ninactive_file 0')
            raise BlockingIOError(errno.EAGAIN, 'partial')

        with patch.object(Path, 'write_text', autospec=True, side_effect=partial) as write:
            self.assertEqual(self.perform(action='reclaim'), {'ok': True, 'freed_bytes': 250 * MIB})
            self.error(409, action='reclaim')
            write.assert_called_once()

    def test_reclaim_reports_cache_before_minus_after(self):
        # Live: a 64 MiB reclaim from a 35 GB cache reported 0 freed, because it took the amount minus what was left.
        import host_actions
        knob = self.mine / 'user@1234.service' / 'memory.reclaim'
        self.write(knob, '')
        group = host_stats.Group('user', 'user1234', 'me', (self.mine,))
        self.write(self.mine / 'memory.stat', f'file {1000 * MIB}\ninactive_file 0')
        original_write = Path.write_text

        def reclaim(path, content, *args, **kwargs):
            original_write(self.mine / 'memory.stat', f'file {936 * MIB}\ninactive_file 0')

        with patch.object(Path, 'write_text', autospec=True, side_effect=reclaim), \
                patch.object(host_actions.os, 'getuid', return_value=1234):
            self.assertEqual(host_actions._reclaim(group, 64 * MIB), {'ok': True, 'freed_bytes': 64 * MIB})
            self.write(self.mine / 'memory.stat', f'file {1000 * MIB}\ninactive_file 0')
            self.assertEqual(host_actions._reclaim(group, 32 * MIB), {'ok': True, 'freed_bytes': 32 * MIB})

    def test_guest_reclaim_partial_and_incus_errors(self):
        def partial(argv, **kwargs):
            self.assertFalse(self.sampler.lock.locked())
            self.assertEqual(argv[:6], ['incus', 'exec', 'worker', '--', 'sh', '-c'])
            self.assertEqual(argv[7:], ['sh', f'{300 * MIB} swappiness=0'])
            self.assertEqual(kwargs['timeout'], 20)
            self.write(self.guest / 'memory.stat', f'file {290 * MIB}\ninactive_file 0')
            return Mock(returncode=1, stdout='', stderr='partial')

        self.run.side_effect = partial
        self.assertEqual(self.perform('lxc:worker', 'reclaim'), {'ok': True, 'freed_bytes': 10 * MIB})
        self.run.side_effect = None
        self.run.return_value = Mock(returncode=1, stdout='', stderr='e' * 500)
        message = self.error(502, 'lxc:worker', 'reclaim')
        self.assertEqual(message.count('e' * 300), 1)
        self.assertNotIn('e' * 301, message)

    def test_bad_input_unknown_and_busy_are_audited(self):
        for params in (dict(pid=True, start=250, signal='TERM'), dict(pid=50, start=250, signal=[]),
                       dict(pid=50, start=-1, signal='TERM')):
            self.error(400, **params)
        self.error(404, 'lxc:invented', 'reclaim')
        with self.actions.ACTION_LOCK:
            self.assertEqual(self.error(409, pid=50, start=250, signal='TERM'),
                             'Another resource action is running.')
        self.open_pid.assert_not_called()
        self.assertEqual(self.audit.call_count, 5)

    def test_action_route_checks_auth_origin_header_and_json(self):
        body = b'{"id":"lxc:missing","action":"reclaim"}'
        handler = self.handler('action', body)
        handler.deny.return_value = True
        handler.do_POST()
        handler.respond.assert_not_called()
        handler.deny.return_value = False
        handler.headers['Origin'] = 'http://another'
        handler.do_POST()
        self.assertEqual(handler.respond.call_args.args[0], 403)
        handler.headers['Origin'] = 'http://localhost'
        del handler.headers['X-Codex-Mobile']
        handler.do_POST()
        self.assertEqual(handler.respond.call_args.args[0], 403)
        handler.headers['X-Codex-Mobile'] = '1'
        handler.do_POST()
        handler.respond.assert_called_with(404, {'error': 'Unknown resource group.'})
        handler = self.handler('action', b'[')
        handler.do_POST()
        self.assertEqual(handler.respond.call_args.args[0], 400)
        self.env['TETHER_RESOURCE_ACTIONS'] = '0'
        handler.do_POST()
        handler.respond.assert_called_with(403, {'error': 'Resource actions are off. Set TETHER_RESOURCE_ACTIONS=1.'})


@unittest.skipUnless(os.path.isdir('/proc/self') and hasattr(os, 'waitid'), 'needs Linux /proc')
class GuestDetailsScriptTests(unittest.TestCase):
    """The real guest script on this host's /proc: one ended or zombie PID must not drop the other records (B1059 review)."""

    def test_ended_and_zombie_pids_keep_other_records(self):
        ended = subprocess.Popen(['true'])
        ended.wait()
        zombie = subprocess.Popen(['true'])
        self.addCleanup(zombie.wait)
        os.waitid(os.P_PID, zombie.pid, os.WEXITED | os.WNOWAIT)  # it has exited and is not reaped: a zombie
        pids = [os.getpid(), zombie.pid, ended.pid]
        run = subprocess.run  # without incus: run the script itself
        with patch.object(host_stats.subprocess, 'run', side_effect=lambda argv, **kwargs: run(
                argv[4:], capture_output=True, timeout=kwargs['timeout'])):
            details = host_stats._guest_process_details('worker', pids)
        self.assertEqual(details[os.getpid()], (Path('/proc/self').owner(), os.getcwd()))
        self.assertEqual(details[zombie.pid][1], None)
        self.assertNotIn(ended.pid, details)

    def test_cut_record_is_ignored(self):
        output = b'7\troot\t/work\x008\troot\t/cut'
        with patch.object(host_stats.subprocess, 'run', return_value=Mock(returncode=0, stdout=output)):
            self.assertEqual(host_stats._guest_process_details('worker', [7, 8]), {7: ('root', '/work')})

import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest import mock

import captain
import captain_box
import captain_net

PROJECT = 'a' * 12
# Inside a Captain box there is no service manager, so these tests cannot start another box there.
NO_BOX = captain_box.missing() or not os.path.exists(f'/run/user/{os.getuid()}/bus')
FAKE = r'''#!/usr/bin/env python3
import json, pathlib, sys
argv, text = sys.argv, sys.stdin.read()
box = pathlib.Path(__file__).parent
schema = json.loads(argv[argv.index('--json-schema') + 1])['properties']
role = 'captain' if 'reply' in schema else 'builder' if 'status' in schema else 'checker'
with open(box / 'calls', 'a') as out: out.write(json.dumps([role, argv, text]) + '\n')
replies = box / role
rows = json.loads(replies.read_text())
row = rows[0]
# Write only to drop a used row: two helpers run at once, and one must not read the file while the other empties it.
if len(rows) > 1: replies.write_text(json.dumps(rows[1:]))
if row.get('hang'):
    print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'sleep  9'}}]}}), flush=True)
    import time; time.sleep(60)
for name, body in row.pop('files', {}).items(): pathlib.Path(name).write_text(body)
print(json.dumps({'type': 'result', 'is_error': False, 'session_id': 's1', 'structured_output': row}))
'''


def until(check, seconds=20):
    end = time.monotonic() + seconds
    while not check():
        if time.monotonic() > end:
            raise AssertionError('timed out')
        time.sleep(.01)


class CaptainTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        (self.bin / 'claude').write_text(FAKE)
        (self.bin / 'claude').chmod(0o755)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.email', 'test@example.com')
        self.git('config', 'user.name', 'Test')
        (self.repo / 'a.py').write_text('old\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'first')
        self.replies(builder=[{'status': 'done', 'summary': 'fixed it', 'files': {'a.py': 'new\n'}}],
                     checker=[{'ok': True, 'summary': 'fine', 'problems': []}],
                     captain=[{'reply': 'Started.', 'jobs': [{'title': 'Fix a', 'ref': 'B1', 'task': 'Fix a.py'}]}])
        for patch in (mock.patch.dict(os.environ, {'PATH': f'{self.bin}:{os.environ["PATH"]}'}),
                      mock.patch.object(captain_box, 'missing', return_value=None),
                      mock.patch.object(captain_box, 'token', return_value='token'),
                      mock.patch.object(captain_box, 'command', side_effect=self.unboxed)):
            patch.start()
            self.addCleanup(patch.stop)
        self.boxes, self.told = [], []
        self.captain = captain.Captain(self.root / 'state' / 'state.json', notify=lambda *args: self.told.append(args))
        self.captain.add_project(PROJECT, 'Test', str(self.repo), 'true')
        self.captain.switch(True)
        self.captain.switch(True, PROJECT)
        self.addCleanup(self.settle)

    def settle(self):
        for job in self.captain.data['jobs']:
            if job['state'] in ('queued', 'working'):
                self.captain.pause(job['id'])
        # A thread saves once more after it leaves `running`, so wait for the threads themselves.
        while mine := [thread for thread in threading.enumerate() if thread.name.startswith('captain-')]:
            mine[0].join(20)
            self.assertFalse(mine[0].is_alive())

    def git(self, *args):
        return captain.git(self.repo, *args)

    def unboxed(self, argv, folder, *, write, memory=captain_box.AGENT_MEMORY, home=None, read=(), door=None, state=None):
        self.boxes.append((argv[0], str(folder), write, memory))
        return argv

    def replies(self, **roles):
        for role, rows in roles.items():
            (self.bin / role).write_text(json.dumps(rows))

    def calls(self, role):
        rows = [json.loads(line) for line in (self.bin / 'calls').read_text().splitlines()]
        return [row for row in rows if row[0] == role]

    def job(self, ident=1):
        return next(job for job in self.captain.state()['jobs'] if job['id'] == ident)

    def begin(self, state='you'):
        self.captain.send(PROJECT, 'Fix a')
        until(lambda: self.captain.data['jobs'] and self.job()['state'] == state)
        return self.job()

    def test_off_by_default_and_for_each_project(self):
        fresh = captain.Captain(self.root / 'other.json')
        fresh.add_project(PROJECT, 'Test', str(self.repo), 'true')
        for ready in (lambda: None, lambda: fresh.switch(True)):
            ready()
            with self.assertRaises(captain.CaptainError):
                fresh.send(PROJECT, 'hello')

    def test_a_job_runs_to_the_question_and_never_ships_alone(self):
        job = self.begin()
        self.assertEqual([row['who'] for row in job['events']], ['Builder', 'Tests', 'Checker'])
        self.assertEqual((job['step'], job['question']['kind'], job['proof']), ('ship', 'ship', {'tests': True, 'checked': True}))
        self.assertEqual(job['files'], [['a.py', 1, 1]])
        self.assertEqual((self.repo / 'a.py').read_text(), 'old\n')  # the person's own checkout is untouched
        self.assertEqual(self.told[-1][:2], (PROJECT, 1))

    def test_only_the_builder_and_tests_may_write(self):
        self.begin()
        write = [(name, ok) for name, _, ok, _ in self.boxes]
        self.assertEqual(write, [('claude', False), ('claude', True), ('bash', True), ('claude', False)])
        self.assertEqual(self.calls('captain')[0][1][self.calls('captain')[0][1].index('--tools') + 1], '')
        self.assertNotIn('Agent', ' '.join(self.calls('builder')[0][1]))

    def test_failed_tests_and_findings_go_back_to_the_same_builder(self):
        self.replies(checker=[{'ok': False, 'summary': 'a case is missed', 'problems': ['empty name']},
                              {'ok': True, 'summary': 'fine', 'problems': []}])
        self.begin()
        first, second = self.calls('builder')
        self.assertNotIn('--resume', first[1])
        self.assertEqual(second[1][second[1].index('--resume') + 1], 's1')
        self.assertIn('empty name', second[2])

    def test_a_finding_wins_over_ok(self):
        self.replies(checker=[{'ok': True, 'summary': 'fine', 'problems': ['data loss']}])
        self.assertEqual(self.begin()['question']['kind'], 'stuck')
        self.assertEqual(len(self.calls('builder')), captain.ROUNDS + 1)

    def test_text_only_changes_skip_the_checker(self):
        self.replies(builder=[{'status': 'done', 'summary': 'wrote it', 'files': {'README.md': 'x\n'}}])
        self.assertEqual(self.begin()['question']['kind'], 'ship')
        self.assertEqual(self.calls('checker'), [])

    def test_a_question_takes_one_answer_and_an_old_tap_is_refused(self):
        self.replies(builder=[{'status': 'question', 'summary': 'asked', 'question': 'Which?',
                               'options': [{'label': 'Both', 'detail': ''}]},
                              {'status': 'done', 'summary': 'fixed', 'files': {'a.py': 'new\n'}}])
        asked = self.begin()['question']
        self.captain.answer(1, 'Both', asked['id'])
        with self.assertRaises(captain.CaptainError):
            self.captain.answer(1, 'Both', asked['id'])
        until(lambda: self.job()['state'] == 'you')
        self.assertIn('Both', self.calls('builder')[1][2])

    def test_ship_pushes_only_the_approved_commit(self):
        job = self.begin()
        folder = Path(self.captain.data['jobs'][0]['folder'])
        (folder / 'a.py').write_text('changed later\n')
        captain.git(folder, 'commit', '-qam', 'later')
        with mock.patch.object(captain.subprocess, 'run', wraps=subprocess.run) as run:
            self.captain.answer(1, 'Open pull request', job['question']['id'])
            until(lambda: self.job()['state'] == 'failed')
        self.assertFalse([call for call in run.call_args_list if 'push' in call[0][0] or 'gh' in call[0][0]])

    def test_ship_opens_the_pull_request(self):
        remote = self.root / 'remote.git'
        subprocess.run(['git', 'init', '-q', '--bare', str(remote)], check=True)
        self.git('remote', 'add', 'origin', str(remote))
        (self.bin / 'gh').write_text(f'#!/bin/sh\necho "$2" >> {self.bin}/gh-calls\n[ "$2" = list ] && cat {self.bin}/open 2>/dev/null\n'
                                       '[ "$2" = create ] && echo https://example.com/pull/7\nexit 0\n')
        (self.bin / 'gh').chmod(0o755)
        job = self.begin()
        self.captain.answer(1, 'Open pull request', job['question']['id'])
        until(lambda: self.job()['state'] == 'done')
        self.assertEqual(self.job()['result'], 'https://example.com/pull/7')
        self.assertIn(job['branch'], captain.git(remote, 'branch', '--list'))
        # A restart after GitHub opened it: the job finds that pull request and opens no second one.
        (self.bin / 'open').write_text('https://example.com/pull/7')
        self.captain.data['jobs'][0]['state'] = 'queued'
        self.captain.pump()
        until(lambda: self.job()['state'] == 'done')
        self.assertEqual((self.bin / 'gh-calls').read_text().split(), ['list', 'create', 'list'])

    def test_limit_queues_the_rest_and_pause_frees_the_place(self):
        self.replies(builder=[{'hang': True}],
                     captain=[{'reply': 'Started.', 'jobs': [{'title': f'Job {n}', 'task': 'x'} for n in range(3)]}])
        self.captain.send(PROJECT, 'three')
        states = lambda: [job['state'] for job in self.captain.state()['jobs']]  # noqa: E731
        until(lambda: states() == ['working', 'working', 'queued'] and self.job()['live'])
        self.assertEqual((self.job()['live'][0]['text'], self.job()['helper']), ('Running sleep 9', 'Builder'))
        process = self.captain.live[1]
        self.captain.pause(1)
        until(lambda: states() == ['paused', 'working', 'working'])
        self.assertIsNotNone(process.poll())

    def test_a_restart_queues_working_jobs_and_keeps_questions(self):
        self.begin()
        self.captain.data['jobs'].append({**self.captain.data['jobs'][0], 'id': 2, 'state': 'working'})
        self.captain._save()
        again = captain.Captain(self.captain.file)
        self.assertEqual([job['state'] for job in again.data['jobs']], ['you', 'queued'])
        self.captain.data['jobs'].pop()

    def test_a_restart_while_the_builder_runs_keeps_the_folder_and_installs_nothing(self):
        self.replies(builder=[{'hang': True}])
        self.captain.send(PROJECT, 'Fix a')
        until(lambda: self.captain.data['jobs'] and self.job()['live'])
        saved = self.captain.file.read_text()  # what a restart at this moment finds
        self.captain.pause(1)
        until(lambda: not self.captain.running)
        job = json.loads(saved)['jobs'][0]
        self.assertEqual((job['state'], job['base']), ('working', self.git('rev-parse', 'HEAD').strip()))
        (Path(job['folder']) / 'part.py').write_text('half\n')
        file = self.root / 'again' / 'state.json'
        file.parent.mkdir()
        file.write_text(saved)
        self.replies(builder=[{'status': 'done', 'summary': 'fixed', 'files': {'a.py': 'new\n'}}])
        with mock.patch.object(captain.worktrees, 'create', side_effect=AssertionError('a second folder')), \
                mock.patch.object(captain.worktrees.worktree_deps, 'install', side_effect=AssertionError('installed')):
            again = captain.Captain(file)
            again.pump()
            until(lambda: not again.running)
        self.assertEqual(again.data['jobs'][0]['question']['kind'], 'ship')
        self.assertEqual([row[0] for row in again.data['jobs'][0]['files']], ['a.py', 'part.py'])

    def test_a_pause_between_two_steps_stays_a_pause_when_captain_goes_off(self):
        def step(job):
            self.captain.pause(job['id'])
            self.captain.switch(False)
        with mock.patch.object(self.captain, '_build', side_effect=step):
            self.begin('paused')
            until(lambda: not self.captain.running)
        self.assertEqual(self.job()['state'], 'paused')

    def test_a_restart_before_the_folder_is_saved_takes_a_new_one(self):
        real = captain.worktrees.create

        def cut(*args):
            real(*args)
            raise OSError('the server stopped here')
        with mock.patch.object(captain.worktrees, 'create', side_effect=cut):
            self.begin('failed')
        left = self.git('worktree', 'list').splitlines()[-1].split()[0]
        self.captain.resume(1)
        until(lambda: self.job()['state'] == 'you')
        self.assertEqual(self.job()['question']['kind'], 'ship')
        self.assertNotEqual(self.captain.data['jobs'][0]['folder'], left)

    def test_switching_off_stops_after_the_running_step(self):
        gate = self.root / 'gate'
        self.captain.add_project(PROJECT, 'Test', str(self.repo), f'touch {gate}; sleep 1')
        self.captain.send(PROJECT, 'Fix a')
        until(gate.exists)
        self.captain.switch(False)
        until(lambda: self.job()['state'] == 'queued')
        self.assertEqual((self.job()['step'], self.job()['proof']), ('check', {'tests': True}))
        self.captain.switch(True)
        until(lambda: self.job()['state'] == 'you')

    def test_tests_that_change_files_leave_the_commit_alone(self):
        self.captain.add_project(PROJECT, 'Test', str(self.repo), 'echo junk > a.py; echo junk > left.txt')
        self.begin()
        folder = Path(self.captain.data['jobs'][0]['folder'])
        self.assertEqual((folder / 'a.py').read_text(), 'new\n')
        self.assertFalse((folder / 'left.txt').exists())

    def test_output_without_a_newline_stays_within_the_limit(self):
        with mock.patch.multiple(captain, MAX_LINE=1000, MAX_OUTPUT=5000):
            code, output = self.captain._run('x', ['bash', '-c', 'head -c 300000 /dev/zero | tr "\\0" a; echo END'],
                                             self.repo, write=False, timeout=20)
        self.assertEqual(code, 0)
        self.assertLessEqual(len(output), 6000)
        self.assertTrue(output.endswith('END\n'))

    def test_a_damaged_state_starts_off_and_keeps_the_file(self):
        for text in ('{"on": tr', '[]', '{"jobs": {}}', '{"jobs": [{"id": 1}]}'):
            file = self.root / 'damaged' / 'state.json'
            file.parent.mkdir(exist_ok=True)
            file.write_text(text)
            self.assertFalse(captain.Captain(file).state()['on'])
            self.assertIn(text, [kept.read_text() for kept in file.parent.glob('state.broken-*')])

    def test_git_outside_the_box_refuses_a_repository_that_a_helper_made(self):
        mark = self.root / 'escaped'
        evil = self.root / 'evil'
        captain.git(self.root, 'init', '-q', str(evil))
        captain.git(evil, 'config', 'core.fsmonitor', f'touch {mark}; false')
        work = self.root / 'job'
        self.git('worktree', 'add', '-q', '-b', 'job', str(work))
        link = (work / '.git').read_text()

        def refused():
            with self.assertRaises(RuntimeError):
                captain.job_git(self.repo, work, 'add', '-A')
            self.assertFalse(mark.exists())
        shutil.copytree(evil, work / 'sub')
        refused()
        shutil.rmtree(work / 'sub')
        (work / '.git').write_text(f'gitdir: {evil}/.git\n')
        refused()
        (work / '.git').unlink()
        (work / '.git').symlink_to(evil / '.git')
        refused()
        (work / '.git').unlink()
        (work / '.git').write_text(link)
        captain.job_git(self.repo, work, 'add', '-A')

    def test_a_failure_is_said_in_the_chat(self):
        self.replies(builder=[{'status': 'done'}])
        (self.bin / 'claude').write_text(FAKE.replace("'is_error': False", "'is_error': role == 'builder'"))
        self.begin('failed')
        self.assertIn('stopped', self.captain.state()['chats'][PROJECT][-1]['text'])

    def test_a_tab_outside_the_project_repository_sends_nothing(self):
        work = self.root / 'side'
        self.git('worktree', 'add', '-q', '-b', 'side', str(work))
        (work / 'deep').mkdir()
        for project, folder in ((PROJECT, str(self.root)), (PROJECT, 'repo'), (PROJECT, ''), (PROJECT, 7),
                                (None, str(work)), ('f' * 12, str(work))):
            with self.assertRaisesRegex(captain.CaptainError, 'Nothing was sent'):
                self.captain.send(project, 'Fix a', folder)
        self.assertFalse(self.captain.state()['chats'].get(PROJECT))
        self.captain.switch(False, PROJECT)
        with self.assertRaises(captain.CaptainError):
            self.captain.send(PROJECT, 'Fix a', str(work / 'deep'))
        self.captain.switch(True, PROJECT)
        self.captain.send(PROJECT, 'Fix a', str(work / 'deep'))
        self.assertEqual(self.captain.state()['chats'][PROJECT][0]['text'], 'Fix a')


class DoorTests(unittest.TestCase):
    def ask(self, line):
        with captain_net.Door() as door, socket.socket(socket.AF_UNIX) as client:
            client.settimeout(10)
            client.connect(door.path)
            client.sendall(line.encode() + b'\r\n\r\n')
            return client.recv(100).decode()

    def test_only_claude_is_reachable(self):
        with mock.patch.object(captain_net.socket, 'create_connection', side_effect=AssertionError('connected')):
            for host in ('127.0.0.1:443', 'localhost:7683', '169.254.169.254:80', 'example.com:443', 'api.anthropic.com:80',
                         'api.anthropic.com.example.com:443', 'x@api.anthropic.com:443', '[::1]:443', ''):
                self.assertIn('403', self.ask(f'CONNECT {host} HTTP/1.1'), host)
            self.assertIn('403', self.ask('GET http://127.0.0.1:7683/ HTTP/1.1'))

    def test_many_idle_connections_take_no_more_than_the_limit(self):
        def idle():
            return sum('_serve' in str(getattr(thread, '_target', '')) or 'serve' in thread.name for thread in threading.enumerate())
        before = idle()
        with mock.patch.object(captain_net, 'MAX_OPEN', 4), captain_net.Door() as door:
            clients = []
            self.addCleanup(lambda: [client.close() for client in clients])
            for _ in range(30):  # the rest waits in the queue of listen(32)
                client = socket.socket(socket.AF_UNIX)
                client.settimeout(10)
                clients.append(client)
                client.connect(door.path)
            until(lambda: idle() - before >= 4)
            time.sleep(.2)
            self.assertEqual(idle() - before, 4)
            for client in clients[:-1]:
                client.close()
            clients[-1].sendall(b'CONNECT example.com:443 HTTP/1.1\r\n\r\n')
            self.assertIn(b'403', clients[-1].recv(100))  # a place comes free when a connection ends

    def test_an_allowed_host_is_joined_both_ways(self):
        here, far = socket.socketpair()
        with mock.patch.object(captain_net.socket, 'create_connection', return_value=here), captain_net.Door() as door, \
                socket.socket(socket.AF_UNIX) as client, far:
            client.settimeout(10)
            far.settimeout(10)
            client.connect(door.path)
            client.sendall(b'CONNECT api.anthropic.com:443 HTTP/1.1\r\n\r\n')
            self.assertIn(b'200', client.recv(100))
            client.sendall(b'up')
            self.assertEqual(far.recv(10), b'up')
            far.sendall(b'down')
            self.assertEqual(client.recv(10), b'down')


@unittest.skipIf(NO_BOX, 'needs systemd-run, bubblewrap and a user service manager')
class BoxTests(unittest.TestCase):
    def box(self, script, work, **more):
        argv = captain_box.command(['bash', '-c', script], work, memory='300M', **more)
        return subprocess.run(argv, capture_output=True, text=True, timeout=30, env=captain_box.environment())

    def test_the_box_shows_only_its_folder_and_programs(self):
        with TemporaryDirectory(dir=Path.cwd()) as name:
            root = Path(name)
            home, work = root / 'home', root / 'work'
            (home / '.codex').mkdir(parents=True)
            (home / '.codex' / 'auth.json').write_text('secret')
            script = (f'cat {home}/.codex/auth.json; ls -A {home} /run /var /tmp /etc/ssh; ls {Path.cwd()} | wc -l; '
                      f'echo "bus=[$XDG_RUNTIME_DIR$DBUS_SESSION_BUS_ADDRESS$TETHER_PROBE]"; echo x > {home}/out; echo x > {work}/in')
            for write in (True, False):
                work.mkdir()
                with mock.patch.dict(os.environ, {'TETHER_PROBE': 'leaked'}):
                    done = self.box(script, work, write=write, home=home)
                for word in ('secret', 'leaked', 'docker', 'systemd', 'server.py'):
                    self.assertNotIn(word, done.stdout)
                self.assertIn('bus=[]', done.stdout)
                self.assertFalse((home / 'out').exists())
                self.assertEqual((work / 'in').exists(), write)
                shutil.rmtree(work)

    def test_a_helper_that_takes_too_much_memory_is_ended(self):
        with TemporaryDirectory(dir=Path.cwd()) as name:
            done = self.box('echo start; python3 -c "len(bytes([1]) * (400 * 1024 * 1024))"; echo after', name, write=False)
        self.assertEqual((done.stdout, done.returncode), ('start\n', -15), done.stderr)

    def test_the_box_cannot_reach_this_machine(self):
        found = r"""
import socket, sys
for family, address in ((socket.AF_INET, ('127.0.0.1', int(sys.argv[1]))), (socket.AF_INET, ('1.1.1.1', 443)),
                        (socket.AF_INET, ('169.254.169.254', 80)), (socket.AF_UNIX, sys.argv[2]),
                        (socket.AF_UNIX, '/run/docker.sock'), (socket.AF_UNIX, '/run/dbus/system_bus_socket')):
    try:
        socket.socket(family).connect(address); print('REACHED', address)
    except OSError: print('blocked')
"""
        with TemporaryDirectory(dir=Path.cwd()) as name, socket.create_server(('127.0.0.1', 0)) as port, \
                socket.socket(socket.AF_UNIX) as local:
            path = f'/tmp/captain-probe-{os.getpid()}'
            local.bind(path)
            self.addCleanup(os.unlink, path)
            local.listen()
            (Path(name) / 'probe.py').write_text(found)
            done = self.box(f'python3 probe.py {port.getsockname()[1]} {path}', name, write=True)
            self.assertEqual(done.stdout.split(), ['blocked'] * 6, done.stderr)

    def test_a_helper_gets_claude_through_the_door_only(self):
        with TemporaryDirectory(dir=Path.cwd()) as name, captain_net.Door() as door:
            work, fake = Path(name) / 'work', Path(name) / 'fake'
            work.mkdir()
            fake.write_text('#!/bin/bash\necho "args=$*"; ls -A "$HOME" /claude; exec 3<>/dev/tcp/127.0.0.1/3128; '
                            'printf "CONNECT example.com:443 HTTP/1.1\\r\\n\\r\\n" >&3; head -1 <&3; exit 7\n')
            fake.chmod(0o755)
            argv = captain_box.command([str(fake), 'one'], work, write=False, door=door.path)
            done = subprocess.run(argv, capture_output=True, text=True, timeout=30, env=captain_box.environment())
            self.assertIn('args=one', done.stdout, done.stderr)
            self.assertIn('403', done.stdout)
            self.assertEqual(done.returncode, 7)


@unittest.skipIf(NO_BOX, 'needs systemd-run, bubblewrap and a user service manager')
class WorktreeBoxTests(unittest.TestCase):
    def test_a_worktree_below_tmp_reads_history_but_cannot_commit(self):
        with TemporaryDirectory(dir='/tmp') as name:
            repo, work = Path(name) / 'repo', Path(name) / 'work'
            subprocess.run(['git', 'init', '-q', '-b', 'main', str(repo)], check=True)
            who = ('-c', 'user.name=T', '-c', 'user.email=t@example.com')
            captain.git(repo, *who, 'commit', '-q', '--allow-empty', '-m', 'first one')
            captain.git(repo, 'worktree', 'add', '-q', '-b', 'job', str(work))
            script = ('git log --oneline; git ' + ' '.join(who) + ' commit -q --allow-empty -m no && echo COMMITTED; '
                      'rm -f .git; mv .git x; mv x .git; echo bad > .git; ln -sf /tmp .git; echo ok > file')
            link = (work / '.git').read_text()
            argv = captain_box.command(['bash', '-c', script], work, write=True, memory='300M', home=name,
                                       read=captain.Captain._history(work))
            done = subprocess.run(argv, capture_output=True, text=True, timeout=30, env=captain_box.environment())
            self.assertIn('first one', done.stdout, done.stderr)
            self.assertNotIn('COMMITTED', done.stdout)
            self.assertEqual(((work / '.git').is_symlink(), (work / '.git').read_text()), (False, link))
            self.assertIn('file', captain.job_git(repo, work, 'status', '--porcelain'))


if __name__ == '__main__':
    unittest.main()

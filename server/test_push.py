import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import base64
import unittest
from contextlib import contextmanager, redirect_stderr
import fcntl
import file_lock
import io
import json
import multiprocessing
import stat
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import quote
from uuid import uuid4

import push
import server
from own_time import own_time


@contextmanager
def fake_push_service(status):
    class PushError(Exception):
        response = SimpleNamespace(status_code=status)

    with patch.multiple(push, WebPushException=PushError, Vapid02=Mock(),
                        vapid_keys=Mock(return_value=('test key', 'public')), create=True):
        yield PushError


def prune_from_friday(store, endpoint, status, start, reached):
    import friday_agent

    flock = fcntl.flock

    def observe_lock(fd, mode):
        # Wake the server writer when Friday finds its lock held. Without contention,
        # wait for Friday to finish pruning so the server overwrites that change.
        if mode == fcntl.LOCK_EX:
            try:
                return flock(fd, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                reached.set()
        return flock(fd, mode)

    try:
        if not start.wait(10):
            raise AssertionError('The server writer did not read the subscription store.')
        with fake_push_service(status) as PushError:
            def send(subscription_info, **kwargs):
                if subscription_info['endpoint'] == endpoint:
                    raise PushError()

            sender = Mock(side_effect=send)
            topic = {'state': 'open', 'updated': 100, 'title': 'Docs', 'notes': ['note']}
            send_all = push.send_all
            with patch.object(friday_agent.friday_notes, 'listing', return_value={'topics': [topic]}), \
                    patch.object(push, 'send_all', side_effect=lambda payload: send_all(payload, store=store, sender=sender)), \
                    patch.object(fcntl, 'flock', side_effect=observe_lock), redirect_stderr(io.StringIO()) as errors:
                friday_agent.notify_held(100)
            assert not errors.getvalue(), errors.getvalue()
            assert any(call.kwargs['subscription_info']['endpoint'] == endpoint and
                       json.loads(call.kwargs['data'])['tag'] == 'friday-notes' for call in sender.call_args_list)
    finally:
        reached.set()


REAL_VAPID_IDENTITY = push._new_vapid_identity


def fake_vapid_identity():
    """A unique key pair, so the key tests do not need pywebpush (the isolated HOME hides its private copy)."""
    name = uuid4().hex
    return f'PEM {name}', f'public {name}'


def read_vapid_public(path, result, start):
    if not start.wait(10):
        raise AssertionError('The parent did not start the key readers.')
    with patch.object(push, '_new_vapid_identity', side_effect=fake_vapid_identity):
        result.write_text(push.vapid_keys(path)[1])


def read_vapid_public_at_lock(path, result, reached):
    exclusive = file_lock.exclusive

    def observe_lock(lock_path, *, legacy):
        assert lock_path == path.with_name(path.name + '.lock') and legacy is False
        reached.set()
        return exclusive(lock_path, legacy=legacy)

    with patch.object(file_lock, 'exclusive', side_effect=observe_lock), \
            patch.object(push, '_new_vapid_identity', side_effect=fake_vapid_identity):
        result.write_text(push.vapid_keys(path)[1])



class ProjectAlertTests(unittest.TestCase):
    """A project's alert level limits its tabs: a tab can be quieter than its project, not louder."""

    def sent(self, tab, project):
        clock, sent = [0], []
        notifier = push.Notifier(lambda payload, urgent: sent.append(payload), clock=lambda: clock[0],
                                 levels=lambda: {'%1': tab}, delivery=lambda: dict.fromkeys(push.DEFAULT_DELIVERY, 'sound'),
                                 project_level=lambda entry: project)
        entry = {'id': '%1', 'label': 'one:0.0', 'agent': 'claude', 'tmux_session': '$1'}
        for now, state in ((0, 'Working'), (20, 'Idle'), (30, 'Idle')):  # a finished turn is not urgent
            clock[0] = now
            notifier.observe(entry, {'state': state})
        return len(sent)

    def test_the_quieter_of_tab_and_project_applies(self):
        for tab, project, count in (('all', 'all', 1), ('all', 'urgent', 0), ('all', 'off', 0), ('off', 'all', 0), ('urgent', 'all', 0)):
            with self.subTest(tab=tab, project=project):
                self.assertEqual(self.sent(tab, project), count)

    def test_the_level_comes_from_the_tab_project_and_a_failed_read_keeps_alerts(self):
        saved = {'prefs': {'projectAlerts': {'0123456789ab': 'off'}}}
        with patch.object(server.prefs_sync, 'load', return_value=saved), \
                patch.object(server.projects, 'session_project', return_value=('0123456789ab', 'Garden')) as found:
            self.assertEqual(server.tab_project_alerts({'tmux_session': '$1'}), 'off')
            saved['prefs']['projectParents'] = {'ba9876543210': '0123456789ab'}  # a part follows its project
            self.assertEqual(server.project_alerts('ba9876543210'), 'off')
            found.assert_called_once_with('$1', create=False)
            found.side_effect = server.projects.ProjectError(404, 'gone')
            self.assertEqual(server.tab_project_alerts({'tmux_session': '$1'}), 'all')
        with patch.object(server.prefs_sync, 'load', side_effect=OSError):
            self.assertEqual(server.project_alerts('0123456789ab'), 'all')

    def test_captain_follows_the_project_level(self):
        for level, count in (('all', 1), ('important', 1), ('urgent', 0), ('off', 0)):
            with self.subTest(level=level), patch.object(server, 'project_alerts', return_value=level), \
                    patch.object(push, 'send_all') as send:
                server.captain_push('0123456789ab', 3, 'Ready')
                self.assertEqual(send.call_count, count)


class VapidKeyTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'push_keys.json'
        self.generate = self.enterContext(patch.object(push, '_new_vapid_identity', side_effect=fake_vapid_identity))

    def start_process(self, context, target, result, event):
        process = context.Process(target=target, args=(self.path, result, event))
        process.start()
        self.addCleanup(self.close_process, process)
        return process

    @staticmethod
    def close_process(process):
        if process.is_alive():
            process.kill()
        process.join(10)
        process.close()

    def test_child_reuses_key_published_while_it_waits_for_the_lock(self):
        context = multiprocessing.get_context('spawn')
        reached = context.Event()
        lock_path = self.path.with_name(self.path.name + '.lock')
        result = self.path.with_name('child-public')
        parent_key = json.dumps({'private_pem': 'parent PEM', 'public': 'parent public'})
        with file_lock.exclusive(lock_path, legacy=False):
            child = self.start_process(context, read_vapid_public_at_lock, result, reached)
            reached_lock = reached.wait(10)
            self.path.write_text(parent_key)
        child.join(10)
        self.assertEqual(child.exitcode, 0)
        self.assertEqual(result.read_text(), 'parent public')
        self.assertTrue(reached_lock, 'The child did not reach the file lock.')
        self.assertEqual(self.path.read_text(), parent_key)

    def test_four_processes_share_one_new_private_key(self):
        context = multiprocessing.get_context('spawn')
        start = context.Event()
        results = [self.path.with_name(f'child-public-{index}') for index in range(4)]
        children = [self.start_process(context, read_vapid_public, result, start) for result in results]
        start.set()
        for child in children:
            child.join(10)
            self.assertEqual(child.exitcode, 0)
        stored = json.loads(self.path.read_text())
        self.assertTrue(stored['private_pem'])
        self.assertTrue(stored['public'])
        self.assertEqual([result.read_text() for result in results], [stored['public']] * 4)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(list(self.path.parent.glob('*.tmp')), [])

    def test_existing_key_is_read_without_locking_or_writing(self):
        original = b'{ "private_pem": "existing PEM", "public": "existing public" }\n'
        self.path.write_bytes(original)
        with patch.object(file_lock, 'exclusive') as exclusive:
            self.assertEqual(push.vapid_keys(self.path), ('existing PEM', 'existing public'))
        exclusive.assert_not_called()
        self.assertEqual(self.path.read_bytes(), original)

    def test_invalid_content_is_preserved(self):
        for original in (b'bad JSON', b'[]', b'{}', b'{"private_pem": "", "public": "x"}',
                         b'{"private_pem": "x", "public": 1}', b'{"private_pem": "x", "public": ""}'):
            with self.subTest(original=original):
                self.path.write_bytes(original)
                with self.assertRaises(push.KeyFileError) as error:
                    push.vapid_keys(self.path)
                self.assertIn(str(self.path), str(error.exception))
                self.assertIn('Tether does not replace an existing push key file', str(error.exception))
                self.assertIsInstance(error.exception.__cause__, ValueError)
                self.assertEqual(self.path.read_bytes(), original)

    def test_read_error_preserves_existing_key_without_generating_one(self):
        original = b'{"private_pem": "existing PEM", "public": "existing public"}'
        self.path.write_bytes(original)
        read_text = Path.read_text
        denied = PermissionError('key read denied')

        def read(path, *args, **kwargs):
            if path == self.path:
                raise denied
            return read_text(path, *args, **kwargs)

        with patch.object(Path, 'read_text', read):
            with self.assertRaises(push.KeyFileError) as error:
                push.vapid_keys(self.path)
        self.assertIs(error.exception.__cause__, denied)
        self.generate.assert_not_called()
        self.assertEqual(self.path.read_bytes(), original)

    def test_stale_temporary_files_do_not_affect_creation(self):
        stale = [self.path.with_suffix('.tmp'), self.path.with_name('.push_keys.json.stale.tmp')]
        original = '{"private_pem": "stale PEM", "public": "stale public"}'
        for path in stale:
            path.write_text(original)

        pem, public = push.vapid_keys(self.path)
        self.assertNotEqual(public, 'stale public')
        self.assertEqual(json.loads(self.path.read_text()), {'private_pem': pem, 'public': public})
        self.assertEqual([path.read_text() for path in stale], [original, original])

    def test_link_collision_returns_the_key_on_disk(self):
        winner = json.dumps({'private_pem': 'winner PEM', 'public': 'winner public'})

        def publish_winner(_temporary, path):
            path.write_text(winner)
            raise FileExistsError(path)

        with patch.object(push.os, 'link', side_effect=publish_winner) as link:
            self.assertEqual(push.vapid_keys(self.path), ('winner PEM', 'winner public'))
        link.assert_called_once()
        self.assertEqual(self.path.read_text(), winner)
        self.assertEqual(list(self.path.parent.glob('*.tmp')), [])

    @unittest.skipUnless(push.available(), 'pywebpush is not installed')
    def test_real_identity_round_trips(self):
        self.generate.side_effect = REAL_VAPID_IDENTITY
        pem, public = push.vapid_keys(self.path)
        push.Vapid02.from_pem(pem.encode())
        point = base64.urlsafe_b64decode(public + '=' * (-len(public) % 4))
        self.assertEqual((len(point), point[0]), (65, 4))
        self.assertEqual(push.vapid_keys(self.path), (pem, public))


class PushSubscriptionTests(unittest.TestCase):
    @staticmethod
    def subscription(name):
        return {'endpoint': f'https://fcm.googleapis.com/fcm/send/{name}', 'keys': {'p256dh': 'k', 'auth': 'a'}}

    def test_friday_prune_and_server_writes_keep_both_updates(self):
        context = multiprocessing.get_context('spawn')
        expired, kept, edited = map(self.subscription, ('expired', 'kept', 'edited'))
        for writer, status in (('subscribe', 404), ('unsubscribe', 410)):
            with self.subTest(writer=writer, status=status), tempfile.TemporaryDirectory() as folder:
                store = Path(folder) / 'subscriptions.json'
                initial = [expired, kept] if writer == 'subscribe' else [expired, kept, edited]
                push.save({s['endpoint']: {'subscription': s, 'created': 99} for s in initial}, store)

                start, reached = context.Event(), context.Event()
                friday = context.Process(target=prune_from_friday, args=(store, expired['endpoint'], status, start, reached))
                friday.start()
                load = push.load

                def pause_after_read(path):
                    data = load(path)
                    if path == store:
                        start.set()
                        self.assertTrue(reached.wait(10), 'Friday did not reach the subscription write.')
                    return data

                try:
                    with patch.object(push, 'load', side_effect=pause_after_read):
                        if writer == 'subscribe':
                            push.subscribe(edited, store)
                        else:
                            push.unsubscribe(edited['endpoint'], store)
                    friday.join(10)
                    self.assertEqual(friday.exitcode, 0)
                finally:
                    if friday.is_alive():
                        friday.kill()
                    friday.join(2)
                    friday.close()

                expected = [kept, edited] if writer == 'subscribe' else [kept]
                self.assertEqual({key: record['subscription'] for key, record in push.load_strict(store).items()},
                                 {s['endpoint']: s for s in expected})

    def test_late_push_failure_keeps_reregistered_subscription(self):
        subscription = self.subscription('reregistered')
        with tempfile.TemporaryDirectory() as folder, fake_push_service(410) as PushError, \
                own_time(push, time=lambda: 100):
            store = Path(folder) / 'subscriptions.json'
            push.subscribe(subscription, store)

            def reregister(**kwargs):
                push.subscribe(subscription, store)
                raise PushError()

            sender = Mock(side_effect=reregister)
            self.assertEqual(push.send_all({'title': 'test'}, store=store, sender=sender), 0)
            sender.assert_called_once()
            current = push.load_strict(store).get(subscription['endpoint'], {})
            self.assertEqual(current.get('subscription'), subscription)


class PushTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(server.WATCHING, clear=True))
        self.enterContext(patch.dict(server.WATCHED, clear=True))
        self.clock = self.enterContext(own_time(server, monotonic=Mock(return_value=100)))
        self.entry = {'id': '%7', 'label': 'Agent task'}

    def poll(self, watch):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/chat?session=%257' + ('&watch=1' if watch else '')
        handler.headers = {}
        handler.client_address = ('127.0.0.1', 1234)
        handler.respond = Mock()
        with patch.object(handler, 'deny', return_value=False), patch.object(server, 'choose', return_value=self.entry), patch.object(server, 'chat_payload', return_value={}):
            handler.do_GET()
        handler.respond.assert_called_once_with(200, server.with_version({}))

    def test_host_route_returns_short_hostname(self):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/host'
        handler.headers = {}
        handler.client_address = ('127.0.0.1', 1234)
        handler.respond = Mock()
        with patch.object(handler, 'deny', return_value=False), patch.object(server.socket, 'gethostname', return_value='box.example.net'), patch.object(server.host_stats, 'enabled', return_value=False), patch.object(server, 'TTYD_PORT', 0), patch.object(server.office_addon, 'enabled', return_value=False):
            handler.do_GET()
        handler.respond.assert_called_once_with(200, {'name': 'box', 'resources': False, 'terminal': False, 'office': False})

    def test_watch_poll_expires_and_regular_poll_does_not_refresh_it(self):
        self.poll(False)
        self.assertFalse(server.watching('%7'))
        self.poll(True)
        self.assertTrue(server.watching('%7'))
        self.assertFalse(server.watching('%8'))
        self.clock.return_value = 109.9
        self.assertTrue(server.watching('%7'))
        self.poll(False)
        self.clock.return_value = 110
        self.assertFalse(server.watching('%7'))
        self.poll(True)
        self.assertTrue(server.watching('%7'))

    def test_open_stream_stays_watched_after_poll_expires(self):
        self.poll(True)
        server.WATCHING['%7'] = 1
        self.clock.return_value = 200
        self.assertTrue(server.watching('%7'))
        server.WATCHING['%7'] = 0
        self.assertFalse(server.watching('%7'))

    def test_notification_payload_contains_session_and_legacy_url(self):
        for state, kind in [('Approval', 'approval'), ('Input needed', 'input'), ('Idle', 'done')]:
            with self.subTest(state=state):
                send = Mock()
                notifier = push.Notifier(send, settle=0, minimum_work=0, clock=lambda: 100)
                notifier.observe(self.entry, {'state': 'Working'})
                notifier.observe(self.entry, {'state': state})
                payload, urgent = send.call_args.args
                self.assertEqual(payload['session'], '%7')
                self.assertEqual(payload['url'], '/mobile/#session=' + quote('%7', safe=''))
                self.assertEqual(payload['tag'], 'session-%7')
                self.assertEqual(payload['body'], push.Notifier.MESSAGES[kind])
                self.assertEqual(urgent, kind != 'done')
                notifier.observe(self.entry, {'state': state})
                send.assert_called_once()

    def test_approval_push_offers_approve_and_deny_only_for_a_plain_yes_no_prompt(self):
        options = lambda *texts: [{'id': i + 1, 'text': t} for i, t in enumerate(texts)]
        command = {'id': 'abc', 'actionable': True, 'text': '╭──╮\n│ Bash command │\n│   git push -q example-user HEAD │\n│ Push the branch │',
                   'options': options('Yes', "Yes, and don't ask again for git push", 'No, and tell Claude what to do differently (esc)'),
                   'answers': {'approve': 1, 'reject': 3}}
        # The screen parser decides which rows answer "approve" and "reject" (terminal_input.approval `answers`, B967);
        # the notification offers buttons only when both are set and Deny lands on a "No" row.
        cases = [(command, True),
                 (dict(command, actionable=False), False),
                 (dict(command, id=None), False),
                 ({k: v for k, v in command.items() if k != 'answers'}, False),
                 (dict(command, answers={'approve': None, 'reject': 3}), False),
                 (dict(command, answers={'approve': 1, 'reject': None}), False),
                 (dict(command, answers={'approve': 4, 'reject': 3}), False),
                 (dict(command, options=options('Yes', 'Cancel', 'No'), answers={'approve': 1, 'reject': 2}), False),
                 (dict(command, options=options('Yes', 'Exit'), answers={'approve': 1, 'reject': 2}), False),
                 (dict(command, options=options('Yes, run command', 'Yes, and always allow in this conversation', 'No, cancel'),
                       answers={'approve': 1, 'reject': 3}), True),
                 (dict(command, options=options('Yes, auto mode', 'Yes, manually approve edits', 'No, keep planning')), False),
                 (dict(command, options=options('Yes, I trust this folder', 'No, exit')), False),
                 (dict(command, text='Bash command\n  rm -rf build/'), False),
                 (dict(command, text='Bash command\n  git push --force origin main'), False),
                 (dict(command, text='Bash command\n  git push -qf origin main'), False),
                 (dict(command, text='Bash command\n  gcloud run deploy api'), False),
                 (dict(command, text='Bash command\n  echo ' + 'x' * 200), False)]
        for approval, offered in cases:
            with self.subTest(options=[o['text'] for o in approval['options']], answers=approval.get('answers'),
                              actionable=approval['actionable'], id=approval['id']):
                send = Mock()
                notifier = push.Notifier(send, settle=0, minimum_work=0, clock=lambda: 100)
                notifier.observe(dict(self.entry, thread='t1'), {'state': 'Approval', 'approval': approval})
                payload, urgent = send.call_args.args
                self.assertTrue(urgent)
                if offered:
                    self.assertEqual((payload['approval'], payload['thread']), ('abc', 't1'))
                    self.assertEqual(payload['body'], 'Needs approval: Bash command git push -q example-user HEAD Push the branch')
                else:
                    self.assertNotIn('approval', payload)
                    self.assertTrue(payload['body'].startswith('Needs approval: Bash command'))

    def test_antigravity_approval_push_offers_approve_without_deny(self):
        # B967 cut: an Antigravity notification offers Approve and Open; a quick Deny is not bound to the verified chooser.
        approval = {'id': 'abc', 'actionable': True, 'text': 'Requesting permission for:\n   sleep 2',
                    'options': [{'id': 1, 'text': 'Yes, run command'}, {'id': 2, 'text': 'No, cancel'}],
                    'answers': {'approve': 1, 'reject': 2}}
        for agent, deny in (('antigravity', False), ('claude', None), ('codex', None)):
            with self.subTest(agent=agent):
                send = Mock()
                notifier = push.Notifier(send, settle=0, minimum_work=0, clock=lambda: 100)
                notifier.observe(dict(self.entry, agent=agent, thread='t1'), {'state': 'Approval', 'approval': approval})
                payload = send.call_args.args[0]
                self.assertEqual(payload['approval'], 'abc')
                self.assertEqual(payload.get('deny'), deny)

    def test_notifier_does_not_send_while_watched(self):
        self.poll(True)
        send = Mock()
        notifier = push.Notifier(send, server.watching, settle=0, clock=lambda: self.clock.return_value)
        notifier.observe(self.entry, {'state': 'Approval', 'approval': {'id': 'first'}})
        send.assert_not_called()
        self.clock.return_value = 111
        notifier.observe(self.entry, {'state': 'Input needed', 'attention': {'id': 'second'}})
        self.assertEqual(send.call_args.args[0]['session'], '%7')


class OpenedTabPushTests(unittest.TestCase):
    def setUp(self):
        self.send = Mock()
        self.clock = Mock(return_value=1_800_000_000)
        self.entry = {'id': '%1', 'agent': 'antigravity', 'thread': None, 'owner_pid': 1, 'writable': True}
        self.enterContext(patch.multiple(server, NOTIFIER=self.notifier(), TASK_SEND_AT={}, TASK_USER_AT={}))
        self.status = self.enterContext(patch.object(server, 'shared_status'))
        self.run = self.enterContext(patch.object(server.subprocess, 'run'))
        self.prefs = self.enterContext(patch.object(server.prefs_sync, 'load', return_value={'prefs': {}}))
        self.list_panes(('%1', '', {'owner_pane': '%2', 'sent_at': 0, 'kind': 'own'}))

    def notifier(self, **options):
        options.setdefault('delivery', lambda: dict(push.DEFAULT_DELIVERY, low='silent'))
        options.setdefault('settle', 0)
        return push.Notifier(self.send, clock=self.clock, **options)

    def list_panes(self, *rows):
        self.run.return_value = SimpleNamespace(returncode=0, stdout=''.join(
            f'{pane}\t{group_by}\t\t{json.dumps(record) if record else ""}\t$1\t\t\t\t\n'
            for pane, group_by, record in rows))

    def observe(self, state, **status):
        self.status.return_value = dict(status, state=state)
        return server._observe_push([self.entry])

    def finish(self, duration=6, state='Idle', **status):
        self.clock.return_value += duration
        self.observe(state, **status)

    def deliveries(self):
        return [(payload['priority'], urgent) for payload, urgent in (call.args for call in self.send.call_args_list)]

    def test_tmux_opener_controls_priority_even_if_dead_or_moved(self):
        opened = {'owner_pane': '%9', 'sent_at': 0}
        self.list_panes(('%1', '', dict(opened, kind='helper', owner_pane='%2')),
                        ('%2', '', None), ('%3', '', dict(opened, kind='own')),
                        ('%4', 'user', dict(opened, moved_by='user')),
                        ('%5', 'user', dict(opened, kind='own', owner_pane='%5')))
        entries = [dict(self.entry, id=pane) for pane in ('%1', '%2', '%3', '%4', '%5')]
        self.status.return_value = {'state': 'Working'}
        server._observe_push(entries)
        self.clock.return_value += 6
        self.status.return_value = {'state': 'Idle'}
        server._observe_push(entries)
        self.assertEqual({payload['session']: payload['priority'] for payload, _ in
                          (call.args for call in self.send.call_args_list)},
                         {'%1': 'low', '%2': 'important', '%3': 'low', '%4': 'low', '%5': 'important'})
        self.assertEqual(self.run.call_count, 2)
        self.assertIn('#{@tether_helper}', self.run.call_args.args[0][-1])
        self.prefs.assert_not_called()

    def test_opened_tab_obeys_low_delivery_off(self):
        server.NOTIFIER = self.notifier(delivery=lambda: push.DEFAULT_DELIVERY)
        self.observe('Working')
        self.finish()
        self.send.assert_not_called()

    def test_mak_send_to_an_opened_tab_does_not_raise_its_finish(self):
        # Only the tab's opener decides; Mak gets these finishes with Low delivery on.
        for steer in (False, True):
            with self.subTest(steer=steer):
                self.send.reset_mock()
                server.task_user_delivery(self.entry)
                self.observe('Working')
                if steer:
                    server.task_user_delivery(self.entry)
                self.finish()
                self.assertEqual(self.deliveries(), [('low', False)])

    def test_opened_tab_keeps_urgent_notifications(self):
        server.NOTIFIER = self.notifier(reply=lambda _: 'Work continues.\nNext: Choose a branch.\nNeeds you: yes')
        for state in ('Approval', 'Input needed', 'Idle'):
            self.observe('Working')
            self.finish(state=state)
        self.assertEqual(self.deliveries(), [('urgent', True)] * 3)
        self.assertEqual(self.send.call_args.args[0]['body'], 'Needs you: Choose a branch.')

    def test_test_tabs_skip_finished_approval_and_input_pushes(self):
        helper = {'owner_pane': '%2', 'sent_at': 0, 'kind': 'helper'}
        outcomes = (
            ('Idle', {}),
            ('Approval', {'approval': {'id': 'permission', 'text': 'Allow access to the folder?'}}),
            ('Input needed', {'attention': {'id': 'question', 'text': 'Which branch?'}}),
        )
        for agent in ('antigravity', 'claude'):
            for state, status in outcomes:
                with self.subTest(agent=agent, state=state):
                    self.entry['agent'] = agent
                    self.send.reset_mock()
                    server.NOTIFIER = self.notifier(reply=lambda _: 'Choose a branch.\nNeeds you: yes')
                    self.list_panes(('%1', '', dict(helper, test={'agent': agent})))
                    self.observe('Working')
                    self.finish(state=state, **status)
                    self.send.assert_not_called()
                    sampled, tests = self.observe(state, **status)
                    self.assertEqual(tests, {'%1'})
                    # B895: the test tab's status is still sampled for review-link recovery; only pushes skip it.
                    self.assertEqual(sampled['%1']['state'], state)
                    self.send.assert_not_called()

                    self.list_panes(('%1', '', helper))
                    self.observe('Working')
                    self.finish(state=state, **status)
                    self.assertEqual(self.deliveries(), [('urgent', True)])

                    self.send.reset_mock()
                    self.list_panes(('%1', '', dict(helper, test={'agent': agent})))
                    with patch.object(server.optimizations, 'enabled', return_value=False):
                        self.observe('Working')
                        self.finish(state=state, **status)
                    self.assertEqual(self.deliveries(), [('urgent', True)])

    def test_tmux_read_failure_clears_previous_opened_tabs(self):
        self.observe('Working')
        self.finish()
        self.observe('Working')
        self.run.return_value = SimpleNamespace(returncode=1, stdout='')
        with redirect_stderr(io.StringIO()):
            self.finish()
        self.assertEqual(self.deliveries(), [('low', False), ('important', False)])


class ReplyPreviewTests(unittest.TestCase):
    def notify(self, state, reply, **status):
        send = Mock()
        notifier = push.Notifier(send, settle=0, minimum_work=0, clock=lambda: 100, reply=reply)
        entry = {'id': '%7', 'label': 'Task'}
        notifier.observe(entry, {'state': 'Working'})
        notifier.observe(entry, dict(status, state=state))
        return send.call_args.args[0]['body']

    def test_snippet_cleans_markdown(self):
        text = '# Result\n- **Fixed** _the_ `file_name`.\n1. See [details](https://example.test).\n' \
               '> ~~Old~~\n```python\nprint("hidden")\n```\nNext\n~~~sh\necho hidden\n~~~'
        self.assertEqual(push.reply_summary(text), 'Result Fixed the file_name. See details. Old [code] Next [code]')
        self.assertEqual(push.reply_summary('## Title\n===\n* [Guide][docs]\n[docs]: https://example.test'), 'Title Guide')
        self.assertEqual(push.reply_summary('Before\n```sh\nunclosed code'), 'Before [code]')

    def test_snippet_collapses_whitespace_and_truncates(self):
        self.assertEqual(push.reply_summary(' a\n\t b   c '), 'a b c')
        self.assertEqual(push.reply_summary('x' * 160), 'x' * 160)
        self.assertEqual(push.reply_summary('x' * 161), 'x' * 159 + '…')
        self.assertEqual(push.reply_summary(None), '')
        table = 'Each window shows its status.\n\n| Window | Item | Now |\n|---|---|---|\n| uncategorized | t | done |'
        self.assertEqual(push.reply_summary(table), 'Each window shows its status.')
        self.assertEqual(push.reply_summary('| Window | Now |\n| :--- | ---: |\n| one | done |'), 'Window · Now one · done')

    def test_done_body_uses_reply(self):
        self.assertEqual(self.notify('Idle', Mock(return_value='**Work continues.**\nNeeds you: no')), 'Work continues.')

    def test_done_body_uses_urgent_text_then_next_then_the_last_line(self):
        for reply, expected in (
                ('Work continues.\nNext: Choose a branch.', 'Needs you: Choose a branch.'),
                ('Work continues.\nNext: Choose a branch.\n**Urgent:** Restore access now.', 'Urgent: Restore access now.'),
                ('Work continues.\nChoose a branch.', 'Needs you: Choose a branch.'),
                ('', 'Needs you')):
            with self.subTest(reply=reply):
                self.assertEqual(self.notify('Idle', Mock(return_value=reply + '\nNeeds you: yes')), expected)

    def test_done_body_shows_not_checked_after_urgent_and_needs_you(self):
        partial = 'Compared the article.\nNot checked: checked 5 of 70 practices\n'
        self.assertEqual(self.notify('Idle', Mock(return_value=partial + 'Needs you: no')),
                         'Not checked: checked 5 of 70 practices')
        self.assertEqual(self.notify('Idle', Mock(return_value=partial + 'Next: Check the rest?\nNeeds you: yes')),
                         'Needs you: Check the rest?')
        self.assertEqual(self.notify('Idle', Mock(return_value=partial + 'Urgent: Prod is down.\nNeeds you: yes')),
                         'Urgent: Prod is down.')

    def test_input_prefers_question_then_attention_text_then_reply(self):
        reply = Mock(return_value='Which **file**?')
        self.assertEqual(self.notify('Input needed', reply, attention={'question': 'Which branch?', 'text': 'Menu'}),
                         'Needs your input: Which branch?')
        self.assertEqual(self.notify('Input needed', reply, attention={'text': 'Choose a folder.'}),
                         'Needs your input: Choose a folder.')
        reply.assert_not_called()
        self.assertEqual(self.notify('Input needed', reply), 'Needs your input: Which file?')

    def test_empty_reply_and_parser_errors_preserve_plain_bodies(self):
        for reply in (Mock(return_value=''), Mock(side_effect=RuntimeError('parser failed'))):
            self.assertEqual(self.notify('Idle', reply), 'Finished')
            self.assertEqual(self.notify('Input needed', reply), 'Needs your input')

    def transcript(self, agent, records):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(folder) / 'transcript.jsonl'
        path.write_text(''.join(json.dumps(record) + '\n' for record in records))
        return {'agent': agent, 'transcript': str(path)}

    def test_claude_uses_last_assistant_text_not_tools_thinking_or_debug_copies(self):
        entry = self.transcript('claude', [
            {'type': 'assistant', 'message': {'role': 'assistant', 'content': 'Earlier'}},
            {'type': 'assistant', 'message': {'role': 'assistant', 'content': [
                {'type': 'thinking', 'thinking': 'Private reasoning'}, {'type': 'text', 'text': 'Last reply'}]}},
            {'type': 'assistant', 'message': {'role': 'assistant', 'content': [
                {'type': 'tool_use', 'id': 'tool', 'name': 'Bash', 'input': {'command': 'echo tool'}}]}},
            {'type': 'api-request-blob', 'message': {'role': 'assistant', 'content': 'Debug copy'}},
            {'type': 'user', 'message': {'role': 'user', 'content': 'Next request'}},
        ])
        self.assertEqual(server.notification_reply(entry), 'Last reply')

    def test_codex_uses_response_item_not_event_copy_reasoning_or_tool_output(self):
        def message(text, **extra):
            return {'type': 'response_item', 'payload': dict(type='message', role='assistant',
                    content=[{'type': 'output_text', 'text': text}], **extra)}
        entry = self.transcript('codex', [message('Commentary', phase='commentary'), message('Final reply', phase='final_answer'),
            {'type': 'response_item', 'payload': {'type': 'reasoning', 'summary': 'Reasoning'}},
            {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'tool', 'output': 'Tool output'}},
            {'type': 'event_msg', 'payload': {'type': 'agent_message', 'message': 'Event copy'}},
            {'type': 'event_msg', 'payload': {'type': 'task_complete'}},
        ])
        self.assertEqual(server.notification_reply(entry), 'Final reply')

    def test_antigravity_uses_latest_step_and_last_version_of_step(self):
        entry = self.transcript('antigravity', [
            {'type': 'PLANNER_RESPONSE', 'step_index': 1, 'content': 'Plan'},
            {'type': 'AGENT_RESPONSE', 'step_index': 3, 'content': 'Partial'},
            {'type': 'AGENT_RESPONSE', 'step_index': 3, 'content': 'Final reply'},
            {'type': 'PLANNER_RESPONSE', 'step_index': 2, 'content': 'Older step updated'},
            {'type': 'USER_INPUT', 'step_index': 4, 'content': 'Question'},
            {'type': 'ERROR_MESSAGE', 'step_index': 5, 'content': 'Error'},
        ])
        self.assertEqual(server.notification_reply(entry), 'Final reply')
        planner = self.transcript('antigravity', [{'type': 'PLANNER_RESPONSE', 'content': 'Planner reply'}])
        self.assertEqual(server.notification_reply(planner), 'Planner reply')

    def test_transcript_missing_or_parser_throws_still_sends(self):
        entry = self.transcript('claude', [{'type': 'assistant', 'message': {'role': 'assistant', 'content': 'Reply'}}])
        with patch.object(server, 'claude_consume', side_effect=RuntimeError('bad parser')):
            self.assertEqual(self.notify('Idle', lambda _: server.notification_reply(entry)), 'Finished')
        Path(entry['transcript']).unlink()
        self.assertEqual(self.notify('Idle', lambda _: server.notification_reply(entry)), 'Finished')
        self.assertEqual(self.notify('Input needed', lambda _: server.notification_reply(entry)), 'Needs your input')

    def test_tail_is_bounded_and_skips_clipped_and_malformed_records(self):
        entry = self.transcript('antigravity', [{'type': 'AGENT_RESPONSE', 'content': 'Last reply'}])
        path = Path(entry['transcript'])
        path.write_bytes(b'x' * (server.NOTIFICATION_TAIL_BYTES * 2) + b'\nnull\ninvalid\n' + path.read_bytes() + b'{"partial":')
        real_open = open
        streams = []
        def tracked_open(*args):
            stream = self.enterContext(real_open(*args))
            wrapped = Mock(wraps=stream)
            wrapped.__enter__ = Mock(return_value=wrapped)
            wrapped.__exit__ = Mock(return_value=False)
            streams.append(wrapped)
            return wrapped
        with patch('server.open', side_effect=tracked_open):
            self.assertEqual(server.notification_reply(entry), 'Last reply')
        streams[0].read.assert_called_once_with(server.NOTIFICATION_TAIL_BYTES)
        path.write_bytes(b'x' * (server.NOTIFICATION_TAIL_BYTES * 2))
        self.assertEqual(server.notification_reply(entry), '')


class MuteTests(unittest.TestCase):
    def test_set_muted_round_trip_and_validation(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder) / 'muted.json'
            self.assertEqual(push.muted(store, 'r1'), [])
            self.assertEqual(push.set_muted('%18', True, store, 'r1'), ['%18'])
            self.assertEqual(push.set_muted('%3', True, store, 'r1'), ['%18', '%3'])
            self.assertEqual(push.set_muted('%18', False, store, 'r1'), ['%3'])
            for bad in ('18', '%x', '../a', None):
                with self.assertRaises(ValueError):
                    push.set_muted(bad, True, store, 'r1')
            with self.assertRaises(ValueError):
                push.set_muted('%3', 'yes', store, 'r1')

    def test_mute_does_not_survive_a_tmux_restart(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder) / 'muted.json'
            push.set_muted('%3', True, store, 'run-a')
            self.assertEqual(push.muted(store, 'run-b'), [])  # %3 is a different pane now
            self.assertEqual(push.muted(store, ''), [])
            self.assertEqual(push.set_muted('%5', True, store, 'run-b'), ['%5'])  # old entries are dropped
            self.assertEqual(push.muted(store, 'run-a'), [])

    def test_muted_pane_sends_nothing(self):
        sent, now = [], [0]
        notifier = push.Notifier(lambda payload, urgent: sent.append(payload), clock=lambda: now[0], muted=lambda: ['%1'])
        for pane in ('%1', '%2'):
            notifier.observe({'id': pane, 'label': pane}, {'state': 'Approval', 'approval': {'id': 'a'}})
        now[0] = 10
        for pane in ('%1', '%2'):
            notifier.observe({'id': pane, 'label': pane}, {'state': 'Approval', 'approval': {'id': 'a'}})
        self.assertEqual([payload['session'] for payload in sent], ['%2'])


class TitleTests(unittest.TestCase):
    def test_title_uses_the_pane_name(self):
        title = push.notification_title
        self.assertEqual(title({'label': 'web:0.1', 'tmux_session': '$0', 'pane_name': 'api'}), 'api · web')
        self.assertEqual(title({'label': 'web:0.1', 'tmux_session': '$0', 'agent_name': 'fix login'}), 'fix login · web')
        self.assertEqual(title({'label': 'explorer-tether', 'tmux_session': '$0', 'agent_name': 'explorer-tether'}), 'explorer-tether')
        self.assertEqual(title({'label': 'web:0.0', 'tmux_session': '$0'}), 'web')
        self.assertEqual(title({'label': 'edgarization-31-oct', 'tmux_session': '$3', 'pane_name': 'review'}), 'review · edgarization-31-oct')
        self.assertEqual(title({'label': 'Agent task'}), 'Agent task')
        self.assertEqual(title({}), 'Agent')


if __name__ == '__main__':
    unittest.main()

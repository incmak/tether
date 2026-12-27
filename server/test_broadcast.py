"""The broadcast broker: skip panes that wait on the user, re-check each pane right before its send, report per pane.
No test touches a real tmux pane: sends are fakes, or terminal_input.submit with a fake `run`."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import closing, nullcontext
import http.client
import importlib.machinery
import importlib.util
import io
import json
import tempfile
import subprocess
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.request import ProxyHandler, build_opener

import broadcast
from own_time import own_time
import server
import terminal_input
from terminal_input import DraftError
from test_terminal_input import Clock

WORKER_THREAD = '17b9c72a-a916-46a0-bc10-bc41a8c6249a'
OTHER_THREAD = '0f8fad5b-d9cb-469f-a165-70867728950e'
BROWSER = {'X-Tether-Client': 'web', 'User-Agent': 'Mozilla/5.0 Chrome/130.0'}


def pane(identifier, agent='claude', **extra):
    return dict({'id': identifier, 'agent': agent, 'writable': True, 'thread': 't' + identifier[1:], 'label': 'work:0.' + identifier[1:],
                 'tmux_session': 'work', 'cwd': '/w'}, **extra)


def load_cli():
    root = Path(__file__).resolve().parent.parent
    loader = importlib.machinery.SourceFileLoader('tether_cli_broadcast', str(root / 'tether'))
    cli = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(cli)
    return cli


class Fake:
    """Pane states and a send log, in call order, so a test can see the status read right before each send."""
    def __init__(self, states, fail=None):
        self.states, self.fail, self.log = dict(states), fail or {}, []

    def status(self, entry):
        self.log.append(('status', entry['id']))
        return {'state': self.states[entry['id']]}

    def send(self, entry, text, state):
        self.log.append(('send', entry['id'], text))
        if entry['id'] in self.fail:
            raise self.fail[entry['id']]
        return 'queued' if state == 'Working' else 'submitted'

    def run(self, text, panes, entries, **options):
        return broadcast.deliver(text, panes, entries=lambda: entries, status=self.status, send=self.send, **options)


class BrokerTests(unittest.TestCase):
    def test_changed_draft_after_enter_is_a_failed_broadcast_row(self):
        clock = Clock()
        target = pane('%1')
        for replacement in ('A different draft.', '[Pasted text #2 +1 lines]'):
            with self.subTest(replacement=replacement):
                run = Mock(return_value=Mock(stdout=''))

                def read(*_, **_options):
                    operation = run.call_args.args[0][1]
                    return {'paste-buffer': ['Reply OK'], 'send-keys': [replacement]}.get(operation, [])

                with patch.object(terminal_input, 'verify'), \
                        patch.object(terminal_input, 'prompt_draft', side_effect=read), \
                        own_time(terminal_input, sleep=clock.sleep, monotonic=clock.monotonic):
                    result = broadcast.deliver('Reply OK', ['%1'], entries=lambda: [target],
                                               status=lambda _: {'state': 'Idle'},
                                               send=lambda entry, text, _: terminal_input.submit(entry, text, run))
                self.assertEqual(result['results'][0]['result'], 'failed')
                self.assertIn('unconfirmed', result['results'][0]['reason'])
                self.assertEqual([call.args[0][-1] for call in run.call_args_list if call.args[0][1] == 'send-keys'],
                                 ['Enter'])

    def test_unverified_and_uncertain_sends_fail_with_their_original_reason(self):
        for error in (terminal_input.DraftUnverified(), terminal_input.DeliveryUncertain()):
            with self.subTest(error=error):
                fake = Fake({'%1': 'Working'}, fail={'%1': error})
                result = fake.run('Send the reply.', ['%1'], [pane('%1')])['results'][0]
                self.assertEqual((result['result'], result['reason']), ('failed', str(error)))
                if isinstance(error, terminal_input.DeliveryUncertain):
                    self.assertIs(result['uncertain'], True)
                else:
                    self.assertNotIn('uncertain', result)
                self.assertEqual(fake.log, [('status', '%1'), ('send', '%1', 'Send the reply.')])

    def test_reports_each_pane_and_never_types_into_one_that_waits(self):
        entries = [pane('%1'), pane('%2', 'codex'), pane('%3'), pane('%4'), pane('%5', 'shell'), pane('%6', 'antigravity')]
        fake = Fake({'%1': 'Idle', '%2': 'Working', '%3': 'Approval', '%4': 'Input needed', '%6': 'Idle'},
                    fail={'%6': DraftError('There is an unsent draft.')})
        out = fake.run('hello', ['%1', '%2', '%3', '%4', '%5', '%6', '%9', '%1'], entries)
        results = {item['pane']: (item['result'], item.get('reason', '')) for item in out['results']}
        self.assertEqual(out['via'], 'direct')
        self.assertEqual([item['pane'] for item in out['results']], ['%1', '%2', '%3', '%4', '%5', '%6', '%9'])  # %1 once
        self.assertEqual(results['%1'], ('sent', ''))
        self.assertEqual(results['%2'], ('sent_busy', ''))
        self.assertEqual(results['%3'], ('skipped', 'Waits on an approval.'))
        self.assertEqual(results['%4'], ('skipped', 'Waits on a question or a picker.'))
        self.assertEqual(results['%5'][0], 'skipped')
        self.assertEqual(results['%6'], ('skipped', 'Its input box has an unsent draft.'))
        self.assertEqual(results['%9'], ('skipped', 'The pane has ended.'))
        sent = [step[1] for step in fake.log if step[0] == 'send']
        self.assertEqual(sent, ['%1', '%2', '%6'])

    def test_state_is_read_right_before_each_send(self):
        fake = Fake({'%1': 'Idle', '%2': 'Idle'})
        original = fake.send

        def send(entry, text, state):  # while %1 gets the text, an approval opens in %2
            if entry['id'] == '%1':
                fake.states['%2'] = 'Approval'
            return original(entry, text, state)
        fake.send = send
        out = fake.run('go', ['%1', '%2'], [pane('%1'), pane('%2')])
        self.assertEqual(fake.log, [('status', '%1'), ('send', '%1', 'go'), ('status', '%2')])
        self.assertEqual([item['result'] for item in out['results']], ['sent', 'skipped'])

    def test_failures_and_stale_conversations(self):
        fake = Fake({'%1': 'Idle', '%2': 'Idle', '%3': 'Idle'},
                    fail={'%1': RuntimeError('An approval appeared during delivery. Check Termius before retrying.'),
                          '%3': RuntimeError('Respond to the pending approval before sending a message.')})
        out = fake.run('x', [{'pane': '%1', 'thread': 't1'}, {'pane': '%2', 'thread': 'old'}, {'pane': '%3', 'thread': 't3'}],
                       [pane('%1'), pane('%2'), pane('%3')])
        self.assertEqual([(item['result'], item['reason']) for item in out['results']],
                         [('failed', 'An approval appeared during delivery. Check Termius before retrying.'),
                          ('skipped', 'The pane changed conversations. Reload and choose again.'),
                          ('skipped', 'Waits on an approval.')])
        self.assertNotIn(('send', '%2', 'x'), fake.log)

    def test_io_failures_after_an_antigravity_paste_keep_the_unsent_note(self):
        # B1038: submit puts the note on an IO error or a timeout after agy's paste; the failed row must say it.
        from terminal_input import UNSENT_KEPT
        failures = {}
        for key, failure in (('%1', OSError(5, 'pipe')), ('%2', subprocess.TimeoutExpired('tmux', 5)),
                             ('%3', OSError(5, 'pipe'))):
            failure.unsent_note = UNSENT_KEPT if key != '%3' else ''
            failures[key] = failure
        fake = Fake({'%1': 'Working', '%2': 'Working', '%3': 'Idle'}, fail=failures)
        out = fake.run('x', ['%1', '%2', '%3'], [pane('%1', 'antigravity'), pane('%2', 'antigravity'), pane('%3')])
        plain = 'Could not confirm delivery. Check the terminal.'
        self.assertEqual([(item['result'], item['reason']) for item in out['results']],
                         [('failed', plain + ' ' + UNSENT_KEPT), ('failed', plain + ' ' + UNSENT_KEPT), ('failed', plain)])

    def test_default_targets_are_the_idle_agents_and_never_the_sender(self):
        fake = Fake({'%1': 'Idle', '%2': 'Working', '%3': 'Idle', '%4': 'Approval'})
        entries = [pane('%1'), pane('%2'), pane('%3', 'codex'), pane('%4'), pane('%5', 'shell')]
        out = fake.run('x', None, entries, exclude='%1')
        self.assertEqual([(item['pane'], item['result']) for item in out['results']], [('%3', 'sent')])
        out = fake.run('x', ['%1'], entries, exclude='%1')
        self.assertEqual(out['results'][0]['reason'], 'This is the sending pane.')

    def test_bad_requests_are_refused(self):
        fake = Fake({'%1': 'Idle'})
        for text, panes, options in (('', ['%1'], {}), ('a\x1b[2J', ['%1'], {}), ('x', ['work'], {}), ('x', '%1', {}),
                                     ('x', ['%1'], {'via': 'carrier pigeon'}), ('x' * 20001, ['%1'], {})):
            with self.assertRaises(ValueError):
                fake.run(text, panes, [pane('%1')], **options)
        self.assertEqual(fake.log, [])

    def test_claude_master_gets_one_message_with_the_targets(self):
        entries = [pane('%1', pane_name='boss'), pane('%2', 'codex', pane_name='api'), pane('%3'), pane('%4', 'codex')]
        fake = Fake({'%1': 'Idle', '%2': 'Working', '%3': 'Approval', '%4': 'Idle'})
        out = fake.run('ship it', ['%1', '%2', '%3', '%4'], entries, via='claude', master='%1', cli='/opt/tether/tether')
        sends = [step for step in fake.log if step[0] == 'send']
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][1], '%1')
        text = sends[0][2]
        self.assertIn('%2 · api · Codex', text)
        self.assertIn('%4 ·', text)
        self.assertNotIn('%3 ·', text)  # it waits on an approval: skipped here, the master never sees it
        self.assertNotIn('- %1 ·', text)
        self.assertIn('/opt/tether/tether broadcast --panes', text)
        self.assertTrue(text.endswith('Message:\nship it'))
        self.assertEqual(out['master']['result'], 'sent')
        self.assertEqual([(item['pane'], item['result']) for item in out['results']],
                         [('%1', 'skipped'), ('%2', 'handed_off'), ('%3', 'skipped'), ('%4', 'handed_off')])

    def test_a_master_that_waits_hands_nothing_off(self):
        fake = Fake({'%1': 'Approval', '%2': 'Idle'})
        out = fake.run('x', ['%2'], [pane('%1'), pane('%2', 'codex')], via='claude', master='%1')
        self.assertEqual(out['master']['result'], 'skipped')
        self.assertEqual(out['results'][0], dict(out['results'][0], result='skipped', reason='The master did not get the message.'))
        self.assertFalse([step for step in fake.log if step[0] == 'send'])
        with self.assertRaises(ValueError):
            fake.run('x', ['%1'], [pane('%1'), pane('%2', 'codex')], via='claude', master='%2')  # not a Claude pane

    def test_master_handoff_distinguishes_an_unconfirmed_send_from_no_send(self):
        for error, reason in (
                (terminal_input.DeliveryUncertain(), 'Delivery to the master is unconfirmed. Check the tab before you retry.'),
                (terminal_input.DraftUnverified(), 'The master did not get the message.')):
            with self.subTest(error=error):
                fake = Fake({'%1': 'Idle', '%2': 'Idle'}, fail={'%1': error})
                out = fake.run('x', ['%2'], [pane('%1'), pane('%2', 'codex')], via='claude', master='%1')
                self.assertEqual(out['master']['result'], 'failed')
                self.assertEqual(out['results'][0]['result'], 'skipped')
                self.assertEqual(out['results'][0]['reason'], reason)


class GuardedPathTests(unittest.TestCase):
    """With the real terminal_input.submit, an approval on screen stops the send before anything is pasted or typed."""
    APPROVAL = ('Accessing workspace:\n\n /srv/app\n\n Quick safety check: Is this a\n project you created or one you\n'
                ' trust?\n\n ❯ No, exit\n   Yes, I trust this folder\n\n Enter to confirm · Esc to cancel')

    def test_an_approval_screen_is_skipped_without_typing(self):
        commands = []

        def run(command, **options):
            commands.append(command[1])
            return SimpleNamespace(stdout=self.APPROVAL if command[1] == 'capture-pane' else '0\tclaude', returncode=0)
        self.assertTrue(terminal_input.approval(self.APPROVAL))
        with patch.object(terminal_input, 'verify'), patch.object(terminal_input, 'leave_scrollback'):
            result = broadcast.send_one('%1', pane('%1'), 'hello', lambda entry: {'state': 'Idle'},
                                        lambda entry, text, state: terminal_input.submit(entry, text, run=run))
        self.assertEqual(result['result'], 'skipped')
        self.assertEqual(result['reason'], 'Waits on an approval.')
        self.assertFalse({'paste-buffer', 'send-keys'} & set(commands))

    def test_a_small_pane_reports_the_full_reason_without_typing(self):
        commands = []
        def run(command, **options):
            commands.append(command)
            output = {'capture-pane': 'reply\nmore reply\noutput\nstatus\n',
                      'display-message': '100\t5\t100\t5\twork\tBugs\tlatest\n',
                      'list-windows': ''}.get(command[1], '')
            return SimpleNamespace(stdout=output, returncode=0)
        entry = pane('%1')
        reason = terminal_input.small_pane_reason(entry, run)
        with patch.object(terminal_input, 'verify'), patch.object(terminal_input, 'leave_scrollback'):
            result = broadcast.send_one('%1', entry, 'hello', lambda entry: {'state': 'Idle'},
                                        lambda entry, text, state: terminal_input.submit(entry, text, run=run))
        self.assertEqual(result['result'], 'failed')
        self.assertEqual(result['reason'], reason)
        self.assertFalse({'paste-buffer', 'send-keys'} & {command[1] for command in commands})


class _EndpointFixture:
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = root / 'review-links.json'
        self.transcript = root / 'worker.jsonl'
        self.transcript.touch()
        self.worker = pane('%1', thread=WORKER_THREAD, registry='/fixture/claude', transcript=str(self.transcript))
        self.sender = pane('%2', 'codex', thread=OTHER_THREAD, codex_binding='open')
        self.enterContext(patch.object(server.auth, 'MODE', 'proxy'))
        self.enterContext(patch.object(server.auth, 'session_value', return_value='fixture-hook'))
        self.verify_caller = self.enterContext(patch.object(server.caller_pane, 'verify'))
        # B1379: these requests stand for the browser, so no process of this user holds the socket in a pane.
        self.enterContext(patch.object(server.caller_pane, 'locate', return_value=None))
        self.enterContext(patch.object(server.audit, '_folder', return_value=root / 'audit'))
        self.enterContext(patch.object(server.audit, '_tab_name', return_value=(None, None)))
        self.enterContext(patch.object(server.review_links, 'FILE', self.store))
        self.enterContext(patch.object(server.review_links, '_feedback_in_flight', {}))
        self.enterContext(patch.object(server, 'TASK_AUTOMATED', {}))
        self.enterContext(patch.object(server, 'TASK_SEND_AT', {}))
        self.enterContext(patch.object(server.ask_bridge, 'enabled', return_value=False))
        self.enterContext(patch.object(server, 'task_user_delivery'))
        self.enterContext(patch.object(server.attention.STORE, 'clear'))
        self.sent = []
        self.proven = True
        entries = [self.worker, self.sender, pane('%3')]
        states = {'%1': 'Idle', '%2': 'Working', '%3': 'Approval'}
        for name, value in (('current_sessions', lambda: entries), ('live_status', lambda entry: {'state': states[entry['id']]}),
                            ('terminal_submit', self.terminal_submit),
                            ('agent_folder', lambda entry: '/w')):
            self.enterContext(patch.object(server, name, value))
        httpd = self.enterContext(ThreadingHTTPServer(('127.0.0.1', 0), server.Handler))
        listener = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        listener.start()
        self.addCleanup(listener.join, 5)
        self.addCleanup(httpd.shutdown)
        self.port = httpd.server_address[1]

    def terminal_submit(self, config, message, *, proof=None):
        self.sent.append((config['id'], message))
        if proof is not None and self.proven:
            proof['delivered'] = True  # the terminal saw the paste and Enter cleared it

    def post(self, body, origin=True, *, path='/mobile/api/broadcast', headers=None):
        request_headers = {'Content-Type': 'application/json', 'X-Codex-Mobile': '1', **(headers or {})}
        if origin:
            request_headers['Origin'] = f'http://127.0.0.1:{self.port}'
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)) as connection:
            connection.request('POST', path, json.dumps(body), request_headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())

    def message(self, headers=BROWSER, **fields):
        body = {'session': '%1', 'thread': WORKER_THREAD, 'message': 'Continue the review.', **fields}
        with patch.object(server.shell_log, 'folder_note', return_value=''):
            return self.post(body, path='/mobile/api/message', headers=headers)

    def save_cap(self, **fields):
        cap = dict(cap=True, worker='%1', worker_thread=WORKER_THREAD, name='Worker', saved_at=time.time(),
                   paused=True, pause_alert_pending=True, counts={'%2': {'rounds': 5}},
                   limit=5, grant_rounds=3, cap_reset='original')
        cap.update(fields)
        self.store.write_text(json.dumps([cap]))
        return cap

    def assert_restarted(self, actor):
        cap, = json.loads(self.store.read_text())
        self.assertEqual(cap['counts'], {})
        for field in ('paused', 'pause_alert_pending', 'limit', 'grant_rounds', 'mak_grants', 'grant_pending'):
            self.assertNotIn(field, cap)
        self.assertNotEqual(cap['cap_reset'], 'original')
        entries = server.audit.query(kinds=['review.restart'])['entries']
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['actor'], actor)
        self.assertEqual(entries[0]['detail']['worker'], '%1')
        server.review_links.check_cap('%1', WORKER_THREAD)

    def assert_cap_unchanged(self, *rows):
        self.assertEqual(json.loads(self.store.read_text()), list(rows))
        self.assertFalse(server.audit.query(kinds=['review.restart'])['entries'])


class EndpointTests(_EndpointFixture, unittest.TestCase):
    def test_sends_through_the_composer_path_and_reports_each_pane(self):
        with patch.object(server.shell_log, 'folder_note', return_value=''):
            status, data = self.post({'message': ' hi all ', 'panes': [
                {'pane': '%1', 'thread': WORKER_THREAD}, {'pane': '%2', 'thread': OTHER_THREAD},
                {'pane': '%3', 'thread': 't3'}]})
        self.assertEqual(status, 200)
        self.assertEqual([(item['pane'], item['result']) for item in data['results']], [('%1', 'sent'), ('%2', 'sent_busy'), ('%3', 'skipped')])
        self.assertEqual(self.sent, [('%1', 'hi all'), ('%2', 'hi all')])

    def test_refuses_bad_input_and_cross_site_posts(self):
        status, data = self.post({'message': '', 'panes': ['%1']})
        self.assertEqual((status, data['error']), (400, 'Enter a message of up to 20000 characters.'))
        status, _ = self.post({'message': 'x', 'panes': ['%1']}, origin=False)
        self.assertEqual(status, 403)
        self.assertEqual(self.sent, [])

    def test_web_message_restarts_saved_cap_once(self):
        self.save_cap()
        self.assertEqual(self.message()[0], 200)
        self.assertEqual(self.message()[0], 200)
        self.assert_restarted({'source': 'ui', 'device': 'Chrome on Computer'})

    def test_legacy_browser_message_restarts_saved_mak_grant_cap(self):
        self.save_cap(mak_grants=1, counts={'%2': {'rounds': 7}}, limit=7, grant_rounds=5)
        self.assertEqual(self.message({'User-Agent': 'Mozilla/5.0 Firefox/130.0'})[0], 200)
        self.assert_restarted({'source': 'unknown', 'device': 'Firefox on Computer'})

    def test_other_message_clients_leave_saved_cap_unchanged(self):
        cap = self.save_cap()
        for headers in (
            dict(BROWSER, **{'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': '%2'}),
            dict(BROWSER, **{'X-Tether-Client': 'claude-canary'}),
            {'User-Agent': 'Python-urllib/3.11'},
            {'User-Agent': 'curl/8.0'},
            {'User-Agent': BROWSER['User-Agent'], 'X-Tether-Hook': 'fixture-hook'},
        ):
            with self.subTest(headers=headers):
                self.assertEqual(self.message(headers)[0], 200)
                self.assert_cap_unchanged(cap)

    def test_a_forged_web_header_from_a_pane_delivers_but_leaves_saved_cap_unchanged(self):
        # B1379: X-Tether-Client: web is a header any process can send. The reset also needs the socket proof.
        cap = self.save_cap()
        for locate in (Mock(return_value=(4321, '%2')), Mock(side_effect=server.caller_pane.Unknown)):
            with self.subTest(locate=locate), patch.object(server.caller_pane, 'locate', locate):
                self.sent.clear()
                self.assertEqual(self.message()[0], 200)
                self.assertEqual(self.sent, [('%1', 'Continue the review.')])
                self.assert_cap_unchanged(cap)
                locate.assert_called()

    def test_command_messages_leave_saved_cap_unchanged(self):
        cap = self.save_cap()
        for message in ('/status', ' /cost ', '/pwd here', '!ls'):
            with self.subTest(message=message):
                self.assertEqual(self.message(message=message)[0], 200)
                self.assert_cap_unchanged(cap)

    def test_a_bang_message_is_a_reply_only_in_antigravity(self):
        # B1894: Antigravity has no shell mode for a sent message, so "!..." goes to its model as normal text.
        for agent, restarts in (('claude', False), ('codex', False), ('antigravity', True)):
            identity = {'codex_binding': 'open'} if agent == 'codex' else {}
            with self.subTest(agent=agent), patch.dict(self.worker, {'agent': agent, **identity}):
                cap = self.save_cap()
                self.assertEqual(self.message(message='/compact')[0], 200)
                self.assert_cap_unchanged(cap)
                self.assertEqual(self.message(message='! fix the first finding')[0], 200)
                if restarts:
                    self.assert_restarted({'source': 'ui', 'device': 'Chrome on Computer'})
                else:
                    self.assert_cap_unchanged(cap)

    def test_a_task_answer_with_a_bang_is_a_reply_only_in_antigravity(self):
        answer = lambda body, entry, run, status, send, **_: send(entry, body['text'], 'Idle')
        for agent, text, restarts in (('claude', '!ls', False), ('codex', '!ls', False), ('antigravity', '!ls', True),
                                      ('claude', 'Go on', True), ('antigravity', '/status', False)):
            entry = dict(self.worker, agent=agent)
            tree = SimpleNamespace(bound=lambda pane, thread: entry, fields={'%1': {}}, run=Mock())
            with self.subTest(agent=agent, text=text), patch.object(server.task_tree_answer, 'answer', answer), \
                    patch.object(server, 'screen_write', return_value=nullcontext()), \
                    patch.object(server, 'send_text') as send:
                server.task_answer({'pane': '%1', 'thread': WORKER_THREAD, 'text': text}, tree, headers=BROWSER)
                self.assertEqual('on_sent' in send.call_args.kwargs, restarts)

    def test_message_restarts_saved_cap_before_the_send_lock_is_released(self):
        self.save_cap()
        held = []
        reply = server.review_links.mak_reply

        def mak_reply(*args, **kwargs):
            held.append(server.SEND_LOCK._lock.locked())
            return reply(*args, **kwargs)

        with patch.object(server.review_links, 'mak_reply', side_effect=mak_reply):
            self.assertEqual(self.message()[0], 200)
        self.assertEqual(held, [True])
        self.assert_restarted({'source': 'ui', 'device': 'Chrome on Computer'})

    def test_unproven_delivery_leaves_saved_cap_unchanged(self):
        # B1071: a Codex paste that never showed in the box, then an empty box, is an accepted send without proof.
        cap = self.save_cap()
        self.proven = False
        self.assertEqual(self.message(), (200, {'accepted': True, 'delivery': 'submitted'}))
        self.assertEqual(self.sent, [('%1', 'Continue the review.')])
        self.assert_cap_unchanged(cap)

    def test_failed_message_leaves_saved_cap_unchanged(self):
        cap = self.save_cap()
        with patch.object(server, 'send_text', side_effect=OSError('delivery failed')):
            self.assertEqual(self.message()[0], 503)
        self.assert_cap_unchanged(cap)

    def test_shell_mode_message_leaves_saved_cap_unchanged(self):
        cap = self.save_cap()
        self.assertEqual(self.message(mode='shell')[0], 200)
        self.assert_cap_unchanged(cap)

    def test_browser_message_ignores_ineligible_caps(self):
        linked = self.save_cap()
        link = dict(worker='%1', worker_thread=WORKER_THREAD, reviewer='%2', reviewer_thread=OTHER_THREAD)
        for rows in (
            [linked, link],
            [dict(linked, paused=server.review_links.UPGRADE_PAUSE)],
            [dict(linked, worker_thread=OTHER_THREAD)],
            [dict(linked, paused=False, counts={'%2': {'rounds': 1}})],
        ):
            with self.subTest(rows=rows):
                self.store.write_text(json.dumps(rows))
                self.assertEqual(self.message()[0], 200)
                self.assert_cap_unchanged(*rows)
        self.store.write_text(json.dumps([linked]))
        with patch.dict(self.worker, {'registry': None}):
            self.assertEqual(self.message()[0], 200)
        self.assert_cap_unchanged(linked)

    def test_browser_message_ignores_cap_during_grant_or_feedback_delivery(self):
        for fields in ({}, {'grant_pending': True, 'mak_grants': 1}):
            with self.subTest(fields=fields), patch.dict(server.review_links._feedback_in_flight, {
                ('%1', WORKER_THREAD): object(),
            }):
                cap = self.save_cap(**fields)
                self.assertEqual(self.message()[0], 200)
                self.assert_cap_unchanged(cap)

    def test_agent_tab_send_leaves_saved_cap_unchanged(self):
        cap = self.save_cap()
        owner = dict(server.helper_tabs.new_record(self.sender), helper_thread=WORKER_THREAD)
        body = {'action': 'send', 'session': '%2', 'pane': '%1', 'message': 'Continue the review.'}
        headers = {'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': '%2', 'X-Tether-Hook': 'fixture-hook'}
        with patch.object(server.helper_tabs, 'load', return_value=(True, owner)), \
                patch.object(server.helper_tabs, 'write_record'), patch.object(server, 'last_reply', return_value=''), \
                patch.object(server, 'shared_status', return_value={'state': 'Idle'}), \
                patch.object(server, 'review_send', return_value='submitted') as send:
            status, data = self.post(body, path=server.agent_tabs.PATH, headers=headers)
        self.assertEqual(status, 200, data)
        send.assert_called_once_with(self.worker, body['message'], 'Idle', held=True, agent_message=True, sender='work:0.2')
        current, = json.loads(self.store.read_text())
        self.assertTrue(current['paused'])
        self.assertEqual(current['cap_reset'], cap['cap_reset'])
        self.assertFalse(server.audit.query(kinds=['review.restart'])['entries'])

    def test_broadcast_cli_headers_keep_the_cap_and_mark_delivery_automated(self):
        cap = self.save_cap()
        cli = load_cli()
        args = cli.argparse.Namespace(text='Continue the review.', panes=['%1'], master=None, json=True)
        opener = build_opener(ProxyHandler({})).open
        for sender in ('%2', ''):
            with self.subTest(sender=sender), \
                    patch.dict(cli.os.environ, {'TMUX_PANE': sender, 'MOBILE_TMUX_PORT': str(self.port)}), \
                    patch('sys.stdout', new_callable=io.StringIO) as out, \
                    patch.object(server.shell_log, 'folder_note', return_value=''), \
                    patch.object(server, 'send_text', wraps=server.send_text) as send:
                self.verify_caller.reset_mock()
                self.assertEqual(cli.broadcast(args, opener=opener), 0)
                self.assertEqual(json.loads(out.getvalue())['results'][0]['result'], 'sent')
                send.assert_called_once_with(self.worker, args.text, 'Idle', user=False)
                digest, _, _ = server.TASK_AUTOMATED[('%1', WORKER_THREAD)][-1]
                self.assertEqual(digest, server.helper_tabs.digest(args.text))
                if sender:
                    self.assertEqual(self.verify_caller.call_args.args[1], sender)
                else:
                    self.verify_caller.assert_not_called()
                self.assert_cap_unchanged(cap)

    def test_task_tree_text_answer_restarts_saved_cap(self):
        cap = self.save_cap()
        ask = {'kind': 'reply', 'since': 1, 'next': 'Which option?'}
        row = {'state': 'Idle', 'ask': ask}
        reply_turn = Mock(return_value=('Which option?\nNeeds you: yes', 2))
        tree = Mock(fields={'%1': {}}, bound=Mock(return_value=self.worker))
        with patch.object(server.attention.STORE, 'reply_identity', return_value=(ask, 2)), \
                patch.object(server, 'notification_reply_turn', reply_turn), \
                patch.object(server, 'live_task_tree', return_value=tree), \
                patch.object(server, 'fresh_status', return_value=row), \
                patch.object(server.shell_log, 'folder_note', return_value=''):
            digest = server.task_tree_answer.prompt_digest(self.worker, row, reply_turn=reply_turn)
            self.assertIsNotNone(digest)
            body = {'pane': '%1', 'thread': WORKER_THREAD, 'digest': digest, 'text': 'Use the second option.'}
            self.assertEqual(self.post(body, path='/mobile/api/task-tree/answer',
                                       headers={'User-Agent': 'curl/8.0'})[0], 200)
            self.assert_cap_unchanged(cap)
            status, data = self.post(body, path='/mobile/api/task-tree/answer', headers=BROWSER)
        self.assertEqual((status, data), (200, {'ok': True}))
        self.assertEqual(self.sent, [('%1', body['text'])] * 2)
        self.assert_restarted({'source': 'ui', 'device': 'Chrome on Computer'})

    def test_task_tree_menu_answers_leave_saved_cap_unchanged(self):
        # B1071: menu_choose has no positive proof that a question card took the answer, so neither answer restarts.
        cap = self.save_cap()
        row = {'state': 'Input needed', 'attention': {'reason': 'menu', 'menu_verified': 'fixture',
               'options': [{'id': 1, 'text': 'Yes'}, {'id': 2, 'text': 'Other', 'free': True}]}}
        tree = Mock(fields={'%1': {}}, bound=Mock(return_value=self.worker))
        with patch.object(server, 'live_task_tree', return_value=tree), \
                patch.object(server, 'fresh_status', return_value=row), \
                patch.object(terminal_input, 'menu_choose') as pick:
            digest = server.task_tree_answer.prompt_digest(self.worker, row, reply_turn=None)
            for answer in ({'choice': 1}, {'text': 'Other answer.'}):
                with self.subTest(answer=answer):
                    body = dict(pane='%1', thread=WORKER_THREAD, digest=digest, **answer)
                    self.assertEqual(self.post(body, path='/mobile/api/task-tree/answer', headers=BROWSER)[0], 200)
                    self.assert_cap_unchanged(cap)
        self.assertEqual(pick.call_count, 2)

    def test_task_tree_text_answer_without_proof_leaves_saved_cap_unchanged(self):
        cap = self.save_cap()
        self.proven = False
        ask = {'kind': 'reply', 'since': 1, 'next': 'Which option?'}
        row = {'state': 'Idle', 'ask': ask}
        reply_turn = Mock(return_value=('Which option?\nNeeds you: yes', 2))
        tree = Mock(fields={'%1': {}}, bound=Mock(return_value=self.worker))
        with patch.object(server.attention.STORE, 'reply_identity', return_value=(ask, 2)), \
                patch.object(server, 'notification_reply_turn', reply_turn), \
                patch.object(server, 'live_task_tree', return_value=tree), \
                patch.object(server, 'fresh_status', return_value=row), \
                patch.object(server.shell_log, 'folder_note', return_value=''):
            digest = server.task_tree_answer.prompt_digest(self.worker, row, reply_turn=reply_turn)
            body = {'pane': '%1', 'thread': WORKER_THREAD, 'digest': digest, 'text': 'Use the second option.'}
            self.assertEqual(self.post(body, path='/mobile/api/task-tree/answer', headers=BROWSER)[0], 200)
        self.assertEqual(self.sent, [('%1', body['text'])])
        self.assert_cap_unchanged(cap)

    def test_saved_cap_store_failure_does_not_fail_accepted_send(self):
        cap = self.save_cap()
        stderr = io.StringIO()
        with patch.object(server.review_links, '_write', side_effect=OSError('review store unavailable')), \
                patch('sys.stderr', stderr):
            self.assertEqual(self.message()[0], 200)
        self.assertEqual(self.sent, [('%1', 'Continue the review.')])
        self.assertIn('review store unavailable', stderr.getvalue())
        self.assert_cap_unchanged(cap)

    def test_failed_restart_report_does_not_fail_accepted_send(self):
        cap = self.save_cap()

        class Broken(io.StringIO):
            def flush(self):
                raise OSError('stderr closed')

        with patch.object(server.review_links, '_write', side_effect=OSError('review store unavailable')), \
                patch('sys.stderr', Broken()):
            self.assertEqual(self.message()[0], 200)
        self.assertEqual(self.sent, [('%1', 'Continue the review.')])
        self.assert_cap_unchanged(cap)

    def test_reply_restarts_a_cap_that_a_store_writer_saves_meanwhile(self):
        # Stop Review holds the store lock while it saves the cap. A reply in that window waits and restarts it.
        result = []
        store_lock = server.review_links._lock
        waiting = threading.Event()

        class Gate:  # marks the moment the reply asks for the store lock, before it can read the store
            def __enter__(self):
                waiting.set()
                store_lock.acquire()

            def __exit__(self, *exc):
                store_lock.release()

        def reply():
            try:
                result.append(server.review_links.mak_reply('%1', WORKER_THREAD, actor={'source': 'ui'}))
            finally:
                waiting.set()  # a reply that decides without the lock ends here: the test sees it at once

        with patch.object(server.review_links, '_lock', Gate()), store_lock:
            worker = threading.Thread(target=reply)
            worker.start()
            self.assertTrue(waiting.wait(5))
            self.assertEqual(result, [], 'the reply decided before the store writer released the lock')
            self.save_cap()
        worker.join(5)
        self.assertEqual(result, [1])
        self.assertEqual(json.loads(self.store.read_text())[0]['counts'], {})


class AgentDeliveryAuthorityTests(_EndpointFixture, unittest.TestCase):
    """B1405: agent messages and broadcasts never reset a live review cap or clear Mak's Needs you reply."""

    def setUp(self):
        super().setUp()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock_now = 1000.0
        self.attention_store = server.attention.Attention(
            root / 'attention.json', clock=lambda: self.clock_now, on_urgent=Mock(),
        )
        self.enterContext(patch.object(server.attention, 'STORE', self.attention_store))
        self.enterContext(patch.object(server.review_links, '_last_sent', {}))
        self.reviewer = pane('%9', 'codex', thread=OTHER_THREAD, codex_binding='open')

    def save_live_paused_cap(self, worker_pane='%1', worker_thread=WORKER_THREAD):
        cap = dict(cap=True, worker=worker_pane, worker_thread=worker_thread, name='Worker',
                   paused=True, counts={self.reviewer['id']: {'rounds': server.review_links.MAX_ROUNDS}},
                   cap_reset='original')
        link = dict(worker=worker_pane, worker_thread=worker_thread,
                    reviewer=self.reviewer['id'], reviewer_thread=OTHER_THREAD,
                    name='Worker', agent='codex', created=1.0, seen_working=False, awaiting=False)
        self.store.write_text(json.dumps([cap, link]))
        return cap, link

    def seed_needs_you(self, target_pane='%1', thread=WORKER_THREAD, text='Choose option A or B.', *, turn_id=None):
        self._ask_seq = getattr(self, '_ask_seq', 0) + 1
        self.attention_store.note_reply(target_pane, thread, f'Next: {text}\nNeeds you: yes',
                                        turn_id or f'turn-ask-{self._ask_seq}')
        ask = self.attention_store.ask(target_pane, thread)
        self.assertIsNotNone(ask)
        return ask

    def run_review_turn(self, worker_entry, *, turn_source=None):
        if turn_source is None:
            now = time.time()
            turn_source = ('user', now + 1.0, now + 2.0)
        entries = [worker_entry, self.reviewer]
        sent_reviews = []
        states = {worker_entry['id']: 'Working', self.reviewer['id']: 'Idle'}
        server.review_links.observe(
            entries, lambda e: {'state': states[e['id']]},
            lambda *args, **kwargs: sent_reviews.append((args, kwargs)) or 'submitted',
            lambda e: '',
            turn_source=lambda e: turn_source,
            worker_reply=lambda e: 'Done.\nNeeds you: no',
            turn_reply=lambda e: 'Done.\nNeeds you: no',
        )
        states[worker_entry['id']] = 'Idle'
        server.review_links.observe(
            entries, lambda e: {'state': states[e['id']]},
            lambda *args, **kwargs: sent_reviews.append((args, kwargs)) or 'submitted',
            lambda e: '',
            turn_source=lambda e: turn_source,
            worker_reply=lambda e: 'Done.\nNeeds you: no',
            turn_reply=lambda e: 'Done.\nNeeds you: no',
        )
        return sent_reviews

    def run_attention_turn(self, worker_entry, reply='Done.\nNeeds you: no', turn_id='turn-agent-1', *, advance=5.0):
        self.attention_store.observe(
            [worker_entry], lambda e: {'state': 'Working'},
            lambda e: (reply, turn_id), lambda e: self.clock_now, lambda e: turn_id,
        )
        self.clock_now += advance
        self.attention_store.observe(
            [worker_entry], lambda e: {'state': 'Idle'},
            lambda e: (reply, turn_id), lambda e: self.clock_now, lambda e: turn_id,
        )

    def test_agent_message_preserves_live_review_cap_and_needs_you(self):
        cases = (
            ('agent-cli', dict(BROWSER, **{'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': '%2'}), Mock(return_value=None)),
            ('forged-web-in-pane', dict(BROWSER), Mock(return_value=(4321, '%2'))),
            ('lookup-unknown', dict(BROWSER), Mock(side_effect=server.caller_pane.Unknown)),
            ('curl', {'User-Agent': 'curl/8.0'}, Mock(return_value=None)),
            ('canary', dict(BROWSER, **{'X-Tether-Client': 'claude-canary'}), Mock(return_value=None)),
        )
        for label, headers, locate in cases:
            with self.subTest(case=label), patch.object(server.caller_pane, 'locate', locate):
                self.sent.clear()
                self.attention_store.asks.clear()
                self.attention_store.turns.clear()
                self.attention_store.checked.clear()
                self.attention_store.latest.clear()
                self.save_live_paused_cap()
                ask = self.seed_needs_you()
                server.task_user_delivery.reset_mock()

                status, data = self.message(headers=headers, message='Check status only.')
                self.assertEqual(status, 200, data)
                self.assertEqual(self.sent, [('%1', 'Check status only.')])
                server.task_user_delivery.assert_not_called()
                # Immediate: Needs you ask is still open.
                self.assertEqual(self.attention_store.ask('%1', WORKER_THREAD)['id'], ask['id'])
                # Later watcher turns: live review cap stays paused and Needs you stays open.
                sent_reviews = self.run_review_turn(self.worker)
                self.assertEqual(sent_reviews, [])
                cap = next(row for row in json.loads(self.store.read_text()) if row.get('cap'))
                self.assertTrue(cap.get('paused'))
                self.assertEqual(cap['cap_reset'], 'original')
                self.run_attention_turn(self.worker, turn_id=f'turn-agent-{label}')
                self.assertEqual(self.attention_store.ask('%1', WORKER_THREAD)['id'], ask['id'])

    def test_agent_broadcast_direct_and_claude_master_preserve_live_cap_and_needs_you(self):
        cases = (
            ('agent-cli', {'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': '%2'}, Mock(return_value=None)),
            ('forged-web-in-pane', dict(BROWSER), Mock(return_value=(4321, '%2'))),
            ('lookup-unknown', dict(BROWSER), Mock(side_effect=server.caller_pane.Unknown)),
            ('curl', {'User-Agent': 'curl/8.0'}, Mock(return_value=None)),
        )
        for via in ('direct', 'claude'):
            for label, headers, locate in cases:
                with self.subTest(via=via, case=label), \
                        patch.object(server.caller_pane, 'locate', locate), \
                        patch.object(server.shell_log, 'folder_note', return_value=''):
                    self.sent.clear()
                    self.attention_store.asks.clear()
                    self.attention_store.turns.clear()
                    self.attention_store.checked.clear()
                    self.attention_store.latest.clear()
                    self.save_live_paused_cap()
                    ask = self.seed_needs_you()
                    server.task_user_delivery.reset_mock()
                    body = ({'message': 'Sync up.', 'panes': [{'pane': '%1', 'thread': WORKER_THREAD}]}
                            if via == 'direct' else
                            {'message': 'Sync up.', 'via': 'claude', 'master': '%1',
                             'panes': [{'pane': '%2', 'thread': OTHER_THREAD}]})

                    status, data = self.post(body, path='/mobile/api/broadcast', headers=headers)
                    self.assertEqual(status, 200, data)
                    self.assertTrue(any(p == '%1' for p, _ in self.sent))
                    server.task_user_delivery.assert_not_called()
                    self.assertEqual(self.attention_store.ask('%1', WORKER_THREAD)['id'], ask['id'])

                    sent_reviews = self.run_review_turn(self.worker)
                    self.assertEqual(sent_reviews, [])
                    cap = next(row for row in json.loads(self.store.read_text()) if row.get('cap'))
                    self.assertTrue(cap.get('paused'))
                    self.assertEqual(cap['cap_reset'], 'original')

                    self.run_attention_turn(self.worker, turn_id=f'turn-bcast-{via}-{label}')
                    self.assertEqual(self.attention_store.ask('%1', WORKER_THREAD)['id'], ask['id'])

    def test_mak_message_and_broadcast_still_clear_needs_you_and_reset_live_cap(self):
        # Control: Mak's browser request still clears Needs you and resets the live review cap.
        self.save_live_paused_cap()
        self.seed_needs_you()
        status, data = self.message(headers=BROWSER, message='Use option A.')
        self.assertEqual(status, 200, data)
        self.assertIsNone(self.attention_store.ask('%1', WORKER_THREAD))
        sent_reviews = self.run_review_turn(self.worker)
        cap = next(row for row in json.loads(self.store.read_text()) if row.get('cap'))
        self.assertNotIn('paused', cap)
        self.assertNotEqual(cap['cap_reset'], 'original')
        self.assertEqual(len(sent_reviews), 1)

        # Broadcast from Mak's browser also clears Needs you and resets the live review cap.
        server.review_links._last_sent.clear()
        self.save_live_paused_cap()
        self.seed_needs_you()
        with patch.object(server.shell_log, 'folder_note', return_value=''):
            status, data = self.post({'message': 'Proceed.', 'panes': [{'pane': '%1', 'thread': WORKER_THREAD}]},
                                     path='/mobile/api/broadcast', headers=BROWSER)
        self.assertEqual(status, 200, data)
        self.assertIsNone(self.attention_store.ask('%1', WORKER_THREAD))
        sent_reviews = self.run_review_turn(self.worker, turn_source=('user', 1020.0, 1021.0))
        cap = next(row for row in json.loads(self.store.read_text()) if row.get('cap'))
        self.assertNotIn('paused', cap)
        self.assertEqual(len(sent_reviews), 1)

    def test_failed_agent_send_rolls_back_only_on_definite_pre_delivery_refusal(self):
        agent_headers = dict(BROWSER, **{'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': '%2'})
        # Definite pre-delivery refusal (DraftError): does not poison Mak's later turn.
        self.save_live_paused_cap()
        self.seed_needs_you()
        with patch.object(server, 'terminal_submit', side_effect=server.DraftError('draft in box')):
            status, _ = self.message(headers=agent_headers, message='Ping')
        self.assertEqual(status, 503)
        cap = next(row for row in json.loads(self.store.read_text()) if row.get('cap'))
        self.assertNotIn('agent_prompt', cap)
        self.run_attention_turn(self.worker, turn_id='turn-mak-after-draft-error')
        self.assertIsNone(self.attention_store.ask('%1', WORKER_THREAD))

        # Uncertain delivery (DeliveryUnknown): stays marked fail-closed.
        self.save_live_paused_cap()
        ask = self.seed_needs_you()
        with patch.object(server, 'terminal_submit', side_effect=server.DeliveryUnknown(evidence={})):
            status, _ = self.message(headers=agent_headers, message='Ping')
        self.assertEqual(status, 503)
        cap = next(row for row in json.loads(self.store.read_text()) if row.get('cap'))
        self.assertIn('agent_prompt', cap)
        self.run_attention_turn(self.worker, turn_id='turn-after-unknown')
        self.assertEqual(self.attention_store.ask('%1', WORKER_THREAD)['id'], ask['id'])

    def test_agent_message_while_busy_keeps_mak_reset_and_blocks_queued_agent_reset(self):
        # B1405 r1 A1: Working(A), agent /message, Working(A), Idle(A), Working(B), Idle(B) for Claude and Codex.
        agent_headers = dict(BROWSER, **{'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': '%2'})
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                self.sent.clear()
                server.review_links._last_sent.clear()
                worker = dict(self.worker, agent=agent)
                if agent == 'codex':
                    worker.pop('registry', None)
                    worker['codex_binding'] = 'open'
                self.save_live_paused_cap()
                entries = [worker, self.reviewer]
                sent_reviews = []
                states = {'%1': 'Working', self.reviewer['id']: 'Idle'}
                turn_read = ('user', 999.0, 1003.0)

                def observe_once(now_at):
                    with patch.object(server.review_links.time, 'time', return_value=now_at):
                        server.review_links.observe(
                            entries, lambda e: {'state': states[e['id']]},
                            lambda *args, **kwargs: sent_reviews.append((args, kwargs)) or 'submitted',
                            lambda e: '',
                            turn_source=lambda e: turn_read,
                            worker_reply=lambda e: 'Done.\nNeeds you: no',
                            turn_reply=lambda e: 'Done.\nNeeds you: no',
                        )

                # 1. Mak's terminal turn A is already Working.
                observe_once(1000.0)
                cap = next(row for row in json.loads(self.store.read_text()) if row.get('cap'))
                self.assertIn('restart', cap)
                self.assertNotIn('agent', cap['restart'])

                # 2. Agent posts /mobile/api/message while the worker is busy.
                with patch.object(server, 'current_sessions', lambda: [worker, self.sender, pane('%3')]), \
                        patch.object(server, 'live_status', lambda e: {'state': 'Working' if e['id'] == '%1' else 'Idle'}), \
                        patch.object(server.review_links.time, 'time', return_value=1001.0):
                    status, data = self.message(headers=agent_headers, message='Queued agent message.')
                self.assertEqual(status, 200, data)
                self.assertEqual(data['delivery'], 'queued')

                # 3. Second Working(A) tick must not credit the agent stamp to Mak's turn A.
                observe_once(1002.0)
                cap = next(row for row in json.loads(self.store.read_text()) if row.get('cap'))
                self.assertNotIn('agent', cap['restart'])
                self.assertIn('agent_prompt', cap)

                # 4. Idle(A): Mak's turn A resets the cap and keeps agent_prompt for queued turn B.
                states['%1'] = 'Idle'
                observe_once(1003.0)
                cap = next(row for row in json.loads(self.store.read_text()) if row.get('cap'))
                self.assertNotIn('paused', cap)
                self.assertNotEqual(cap['cap_reset'], 'original')
                reset_after_a = cap['cap_reset']
                self.assertEqual(len(sent_reviews), 1)
                self.assertIn('agent_prompt', cap)

                # 5. Working(B): queued agent turn B claims the preserved agent_prompt.
                states['%1'] = 'Working'
                observe_once(1004.0)
                cap = next(row for row in json.loads(self.store.read_text()) if row.get('cap'))
                self.assertTrue(cap['restart'].get('agent'))

                # 6. Idle(B): queued agent turn B must not reset the cap.
                states['%1'] = 'Idle'
                turn_read = ('user', 1003.5, 1006.0)
                observe_once(1006.0)
                cap = next(row for row in json.loads(self.store.read_text()) if row.get('cap'))
                self.assertEqual(cap['cap_reset'], reset_after_a)

    def test_two_agent_sends_neither_turn_resets_live_cap(self):
        # B1405 r2 B1 (P2 & P2b): two agent sends (across Working ticks or within one tick) must keep the cap paused
        # across both B1 and B2 for Claude and Codex workers.
        agent_headers = dict(BROWSER, **{'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': '%2'})
        for mode in ('busy-during-working', 'within-one-tick'):
            for agent in ('claude', 'codex'):
                with self.subTest(mode=mode, agent=agent):
                    self.sent.clear()
                    server.review_links._last_sent.clear()
                    worker = dict(self.worker, agent=agent)
                    if agent == 'codex':
                        worker.pop('registry', None)
                        worker['codex_binding'] = 'open'
                    self.save_live_paused_cap()
                    entries = [worker, self.reviewer]
                    sent_reviews = []
                    states = {'%1': 'Idle', self.reviewer['id']: 'Idle'}
                    turn_read = ('user', 900.0, 901.0)

                    def observe_once(now_at, state, read=None):
                        nonlocal turn_read
                        states['%1'] = state
                        if read is not None:
                            turn_read = read
                        with patch.object(server.review_links.time, 'time', return_value=now_at):
                            server.review_links.observe(
                                entries, lambda e: {'state': states[e['id']]},
                                lambda *args, **kwargs: sent_reviews.append((args, kwargs)) or 'submitted',
                                lambda e: '',
                                turn_source=lambda e: turn_read,
                                worker_reply=lambda e: 'Done.\nNeeds you: no',
                                turn_reply=lambda e: 'Done.\nNeeds you: no',
                            )
                        return next(row for row in json.loads(self.store.read_text()) if row.get('cap'))

                    def send_at(now_at, busy, text):
                        with patch.object(server, 'current_sessions', lambda: [worker, self.sender, pane('%3')]), \
                                patch.object(server, 'live_status', lambda e: {'state': 'Working' if busy and e['id'] == '%1' else 'Idle'}), \
                                patch.object(server.review_links.time, 'time', return_value=now_at):
                            status, data = self.message(headers=agent_headers, message=text)
                        self.assertEqual(status, 200, data)

                    observe_once(1000.0, 'Idle')
                    send_at(1001.0, False, 'agent send 1')
                    if mode == 'busy-during-working':
                        observe_once(1002.0, 'Working', ('user', 1001.5, None))
                        send_at(1003.0, True, 'agent send 2')
                        observe_once(1004.0, 'Working')
                    else:
                        send_at(1001.8, True, 'agent send 2')
                        observe_once(1002.0, 'Working', ('user', 1001.5, None))
                    cap_b1 = observe_once(1005.0, 'Idle', ('user', 1001.5, 1005.0))
                    self.assertTrue(cap_b1.get('paused'))
                    self.assertEqual(cap_b1['cap_reset'], 'original')
                    observe_once(1006.0, 'Working', ('user', 1005.5, None))
                    cap_b2 = observe_once(1008.0, 'Idle', ('user', 1005.5, 1008.0))
                    self.assertTrue(cap_b2.get('paused'))
                    self.assertEqual(cap_b2['cap_reset'], 'original')
                    self.assertEqual(sent_reviews, [])

    def test_helper_send_stamps_before_the_paste(self):
        # B1405 r3 C1: the helper's turn can start, and be seen working, before the send returns. It must not reset
        # the live cap, and Mak's next turn must.
        for agent in ('claude', 'codex'):
            for seen_during_send in (False, True):
                with self.subTest(agent=agent, seen_during_send=seen_during_send):
                    worker = dict(self.worker, agent=agent)
                    if agent == 'codex':
                        worker.pop('registry', None)
                        worker['codex_binding'] = 'open'
                    self.save_live_paused_cap()
                    entries = [worker, self.reviewer]
                    states = {'%1': 'Idle', self.reviewer['id']: 'Idle'}
                    turn_read = ('user', 900.0, 901.0)

                    def observe_once(now_at, state, read=None):
                        nonlocal turn_read
                        states['%1'] = state
                        turn_read = read or turn_read
                        with patch.object(server.review_links.time, 'time', return_value=now_at):
                            server.review_links.observe(
                                entries, lambda e: {'state': states[e['id']]},
                                lambda *args, **kwargs: 'submitted', lambda e: '', turn_source=lambda e: turn_read,
                                worker_reply=lambda e: 'Done.\nNeeds you: no',
                                turn_reply=lambda e: 'Done.\nNeeds you: no')
                        return next(row for row in json.loads(self.store.read_text()) if row.get('cap'))

                    def delivered(*args, **kwargs):
                        if seen_during_send:
                            observe_once(1001.8, 'Working', ('user', 1001.5, None))
                        return 'submitted'

                    observe_once(1000.0, 'Idle')
                    with patch.object(server, 'review_send', side_effect=delivered), \
                            patch.object(server.review_links.time, 'time', return_value=1001.0):
                        server._agent_tab_send(worker, 'Follow up', 'Idle')
                    with patch.object(server.review_links.time, 'time', return_value=1002.0):
                        server.review_links.agent_prompt('%1', worker_thread=WORKER_THREAD, stamped=True)
                    observe_once(1003.0, 'Working', ('user', 1001.5, None))
                    cap = observe_once(1005.0, 'Idle', ('user', 1001.5, 1005.0))
                    self.assertEqual(cap['cap_reset'], 'original', "the agent's turn reset the cap")
                    observe_once(1011.0, 'Working', ('user', 1010.0, None))
                    cap = observe_once(1015.0, 'Idle', ('user', 1010.0, 1015.0))
                    self.assertNotEqual(cap['cap_reset'], 'original', "Mak's turn did not reset the cap")


class CliTests(unittest.TestCase):
    def setUp(self):
        self.cli = load_cli()

    def test_posts_to_the_local_broker_and_never_targets_its_own_pane(self):
        seen = {}

        class Reply(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *exc): return False

        def opener(request, timeout):
            seen.update(url=request.full_url, headers=dict(request.header_items()), body=json.loads(request.data))
            return Reply(json.dumps({'via': 'direct', 'results': [{'pane': '%2', 'name': 'api', 'agent': 'codex', 'result': 'sent_busy'}]}).encode())
        args = self.cli.argparse.Namespace(text='hello', panes=['%2,%3', '%4'], master=None, json=False)
        with patch.dict(self.cli.os.environ, {'MOBILE_TMUX_PORT': '7999', 'TMUX_PANE': '%1'}), \
             patch('sys.stdout', new_callable=io.StringIO) as out:
            code = self.cli.broadcast(args, opener=opener)
        self.assertEqual(code, 0)
        self.assertEqual(seen['url'], 'http://127.0.0.1:7999/mobile/api/broadcast')
        self.assertEqual(seen['headers']['Origin'], 'http://127.0.0.1:7999')
        self.assertEqual(seen['headers']['X-codex-mobile'], '1')
        self.assertEqual(seen['headers'].get('X-tether-client'), 'agent-cli')
        self.assertEqual(seen['headers'].get('X-tether-pane'), '%1')
        self.assertEqual(seen['body'], {'message': 'hello', 'via': 'direct', 'master': None, 'exclude': '%1', 'panes': ['%2', '%3', '%4']})
        self.assertIn('%2\tapi\tsent while busy', out.getvalue())


if __name__ == '__main__':
    unittest.main()

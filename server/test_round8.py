"""Round 8 contracts at the bridge, HTTP handler, and notification boundaries."""
import unittest_isolated  # noqa: F401
from test_ask_bridge import (
    BASH, ENTRY, PLAN, SOCKET, fixture,
)
import contextlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, patch

import test_ask_bridge as fixtures

import agents
import ask_bridge as bridge
import auth
import claude_dialog
import paths
import push
import server
import terminal_input


# B695: a Claude screen key names the card it answers. These tests check the hold epoch, which runs before the
# binding check, so the binding itself is stubbed (test_screen_key_proof covers it).
SCREEN = 'b' * 64


class PaneGuardTests(unittest.TestCase):
    registration = fixtures.StoreTests.registration
    register = fixtures.StoreTests.register
    answer = fixtures.StoreTests.answer
    settle_hooks = fixtures.StoreTests.settle_hooks
    post = fixtures.RouteTests.post

    def setUp(self):
        fixtures.StoreTests.setUp(self)
        self.enterContext(patch.object(bridge, 'pending', self.store))
        self.enterContext(patch.object(bridge, 'enabled', return_value=True))
        self.enterContext(patch.object(server, 'verify_screen_key'))

    def assert_blocked(self):
        with self.assertRaises(bridge.ScreenReplyBlocked), bridge.screen_reply(ENTRY):
            self.fail('A reserved pane accepted a write')

    def sampled_status(self, native):
        with patch.object(terminal_input, 'capture', return_value=''), \
                patch.object(terminal_input, 'login_capture', return_value=''), \
                patch.object(terminal_input, 'login_progress', return_value=None), \
                patch.object(terminal_input, '_live_status', return_value=native):
            return server.read_screen_status(ENTRY)

    def test_slow_hook_starts_settle_on_first_dead_sample(self):
        handle = self.register()
        self.answer(handle, 'allow')
        self.assertEqual(self.store.retire(ENTRY, handle), {'state': 'retired'})
        native = {'state': 'Approval', 'approval': {'id': 'native'}}
        before = self.sampled_status(native)['holdEpoch']
        self.now += 5
        self.alive.return_value = False
        with patch.object(server, 'verify'), patch.object(server.subprocess, 'run') as run:
            status = self.sampled_status(native)
            self.assertEqual(status['holdEpoch'], before)
            code, payload = self.post('/mobile/api/key', {'key': 'Enter', 'screenPrompt': SCREEN, 'holdEpoch': before})
            self.assertEqual(code, 409)
            self.assertIn('Claude is applying the answer', payload['error'])
            run.assert_not_called()
            self.now += bridge.SETTLE_SECONDS
            fresh = self.sampled_status(native)['holdEpoch']
            self.assertNotEqual(fresh, before)
            self.assertEqual(self.post('/mobile/api/key', {'key': 'Enter', 'screenPrompt': SCREEN, 'holdEpoch': fresh})[0], 200)
            run.assert_called_once()

    def test_pending_lease_expiry_keeps_live_hook_reserved(self):
        handle = self.register()
        epoch = self.store.epoch(ENTRY['id'])
        self.now += bridge.LEASE_SECONDS
        self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'retired'})
        self.assertIsNone(self.store.attention(ENTRY))
        self.assertEqual(self.store.epoch(ENTRY['id']), epoch)
        self.assert_blocked()
        self.alive.return_value = False
        self.assert_blocked()
        self.now += bridge.SETTLE_SECONDS
        with bridge.screen_reply(ENTRY):
            self.assertNotEqual(self.store.epoch(ENTRY['id']), epoch)

    def test_lifecycle_and_spinner_close_cards_without_releasing_the_pane(self):
        for reason in ('tool', 'turn', 'spinner'):
            with self.subTest(reason=reason):
                handle = self.register()
                epoch = self.store.epoch(ENTRY['id'])
                if reason == 'spinner':
                    # B1678: a spinner closes a card only after its own dialog was on screen.
                    self.store.attention(ENTRY, dialog=True, screen_at=self.now)
                    self.now += 2
                    self.assertIsNotNone(self.store.attention(ENTRY, spinner=True, screen_at=self.now))
                    self.now += 1
                    self.assertIsNone(self.store.attention(ENTRY, spinner=True, screen_at=self.now))
                else:
                    self.resolution = (([fixtures.resolution(BASH, self.now)], 0) if reason == 'tool'
                                       else ([], self.now))
                    self.assertIsNone(self.store.attention(ENTRY))
                self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'retired'})
                self.assertEqual(self.store.epoch(ENTRY['id']), epoch)
                self.assert_blocked()
                self.settle_hooks(ENTRY)
                self.assertNotEqual(self.store.epoch(ENTRY['id']), epoch)
                self.resolution = ([], 0)

    def test_guard_conflicts_are_marked_but_thread_conflicts_are_not(self):
        key = {'key': 'Enter', 'screenPrompt': SCREEN}
        with patch.object(server, 'verify'), patch.object(server.subprocess, 'run') as run:
            with self.subTest(guard='epoch'):
                code, payload = self.post('/mobile/api/key', key)
                self.assertEqual((code, payload.get('hold')), (409, True))
            with self.subTest(guard='reservation'):
                self.register()
                code, payload = self.post('/mobile/api/key', dict(key, holdEpoch=self.store.epoch(ENTRY['id'])))
                self.assertEqual((code, payload.get('hold')), (409, True))
            with self.subTest(guard='thread'):
                code, payload = self.post('/mobile/api/key', dict(key, thread='other-thread'))
                self.assertEqual(code, 409)
                self.assertNotIn('hold', payload)
            run.assert_not_called()

    def test_guarded_routes_resolve_panes_from_the_current_list(self):
        handle = self.register()
        panel = dict(promptId='p', expectedRevision='r', actionId='a', requestId='panel')
        routes = [
            *[(f'/mobile/api/{route}', fields) for route, fields, _ in fixtures.RouteTests.screen_requests()],
            *[(f'/mobile/api/{route}', {}) for route in ('model-options', 'unqueue', 'clear-draft')],
            ('/mobile/api/mode', {'mode': 'default'}),
            ('/mobile/api/model', {'model': 'opus', 'label': 'Opus'}),
            ('/mobile/api/subagent-stop', {'id': 'test'}),
            ('/mobile/api/message', {'message': 'continue'}),
            ('/mobile/api/prompt-action', panel),
            ('/mobile/api/rename', {'pane': ENTRY['id'], 'name': 'Fixture'}),
            ('/mobile/api/pane-name', {'pane': ENTRY['id'], 'name': 'Fixture'}),
            (bridge.ANSWER_PATH, dict(handle, choice='allow', requestId='answer')),
            *[(bridge.HOOK_PATH, dict(self.registration(), **handle, action=action, challenge='A' * 32))
              for action in ('register', 'poll', 'retire')],
        ]

        def select(*, allow_stale=True):
            self.assertFalse(allow_stale, 'guarded pane resolution permits a stale list')
            return [ENTRY]

        for path, fields in routes:
            with self.subTest(path=path, action=fields.get('action'), fields=tuple(fields)):
                body = dict({'session': ENTRY['id'], 'thread': ENTRY['thread']}, **fields)
                handler = fixtures.handler(path, body)
                handler.client_address = ('127.0.0.1', 1234)
                with patch.object(server, 'sessions', side_effect=select) as sessions, \
                        patch.object(auth, 'authenticate_hook', return_value=(body, b'fixture-key')), \
                        patch.object(bridge, 'verify_entry', return_value=SOCKET), \
                        patch.object(server, 'live_status', return_value={'state': 'Idle'}), \
                        patch.object(server.subprocess, 'run') as run:
                    handler.do_POST()
                    # A bound write reads before the send lock and again under it (B1796). select() refuses a stale read.
                    sessions.assert_called_with(allow_stale=False)
                    self.assertLessEqual(sessions.call_count, 2)
                    run.assert_not_called()

    def make_persistent_store(self, path):
        return bridge.Pending(clock=lambda: self.now, monotonic=lambda: self.now,
                              lifecycle=self.lifecycle, path=path)

    def test_restart_with_live_hook_blocks_fresh_epoch_until_death_settles(self):
        for state in ('pending', 'closing'):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'reservations.json'
                self.alive.return_value = True
                self.store = self.make_persistent_store(path)
                handle = self.register()
                if state == 'closing':
                    self.answer(handle, 'allow')
                    self.assertEqual(self.store.retire(ENTRY, handle), {'state': 'retired'})
                old = self.store.epoch(ENTRY['id'])
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(json.loads(path.read_text()), [
                    dict(identity=list(bridge.identity(ENTRY)), pid=456, started='hook-start',
                         main=True, expires=self.now + bridge.MAX_WAIT)])
                self.store = self.make_persistent_store(path)
                with patch.object(bridge, 'pending', self.store), patch.object(server, 'verify'), \
                        patch.object(server.subprocess, 'run') as run:
                    native = dict(state='Input needed', approval={'id': 'old'}, attention={'id': 'old'},
                                  plan={}, menu={}, picker={}, dialog={}, heads_up={})
                    during = self.sampled_status(native)
                    epoch = during['holdEpoch']
                    self.assertNotEqual(epoch, old)
                    self.assertTrue(self.store.held(ENTRY['id']))
                    self.assertEqual(during['state'], 'Working')
                    for field in set(native) - {'state'}:
                        self.assertIsNone(during[field], field)
                    code, payload = self.post('/mobile/api/key', {'key': 'Enter', 'screenPrompt': SCREEN, 'holdEpoch': epoch})
                    self.assertEqual(code, 409)
                    self.assertIn('Claude is applying the answer', payload['error'])
                    run.assert_not_called()
                    with self.assertRaises(bridge.Conflict):
                        self.store.poll(ENTRY, handle)
                    with self.assertRaises(bridge.Conflict):
                        self.answer(handle, 'allow')
                    self.alive.return_value = False
                    self.assertEqual(self.sampled_status(native)['holdEpoch'], epoch)
                    self.now += bridge.SETTLE_SECONDS
                    after = self.sampled_status(native)
                    self.assertEqual(after['attention'], native['attention'])
                    self.assertNotEqual(after['holdEpoch'], epoch)
                    self.assertEqual(self.post('/mobile/api/key', {'key': 'Enter', 'screenPrompt': SCREEN, 'holdEpoch': epoch})[0], 409)
                    run.assert_not_called()
                    self.assertEqual(self.post('/mobile/api/key', {'key': 'Enter', 'screenPrompt': SCREEN, 'holdEpoch': after['holdEpoch']})[0], 200)
                    run.assert_called_once()
                    self.assertEqual(json.loads(path.read_text()), [])

    def test_restart_settles_dead_rows_and_drops_expired_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'reservations.json'
            self.store = self.make_persistent_store(path)
            self.register()
            self.alive.return_value = False
            # The hook may have exited just before the boot: the row settles from the boot, then it is released.
            restored = self.make_persistent_store(path)
            held = restored.sample_epoch(ENTRY)
            self.assertTrue(restored.has_request(ENTRY))
            self.now += bridge.SETTLE_SECONDS
            self.assertNotEqual(restored.sample_epoch(ENTRY), held)
            self.assertFalse(restored.has_request(ENTRY))
            self.assertEqual(json.loads(path.read_text()), [])
            self.store = self.make_persistent_store(path)
            self.register()
            self.alive.return_value = True
            self.now += bridge.MAX_WAIT
            self.assertFalse(self.make_persistent_store(path).has_request(ENTRY))

    def test_only_an_attached_store_reads_or_writes_the_saved_reservations(self):
        # A CLI or a worker imports the module too. Its store must not restore rows or replace the backend's file.
        self.assertIsNone(bridge.Pending().path)
        self.assertIsNone(bridge.pending.path)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'reservations.json'
            self.store = self.make_persistent_store(path)
            self.register()
            saved = path.read_text()
            other = bridge.Pending(clock=lambda: self.now, monotonic=lambda: self.now, lifecycle=self.store.lifecycle)
            self.alive.return_value = False
            other.sample_epoch(ENTRY)
            self.now += bridge.SETTLE_SECONDS
            other.sample_epoch(ENTRY)
            self.assertFalse(other.has_request(ENTRY))
            self.assertEqual(path.read_text(), saved)
            attached = bridge.Pending(clock=lambda: self.now, monotonic=lambda: self.now, lifecycle=self.store.lifecycle)
            attached.attach(path)
            self.assertTrue(attached.has_request(ENTRY))

    def test_corrupt_reservations_load_as_empty_without_logging_the_contents(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'reservations.json'
            path.write_text('{fixture private text')
            with self.assertLogs(bridge.__name__, 'WARNING') as logged:
                self.assertFalse(self.make_persistent_store(path).has_request(ENTRY))
            self.assertEqual(len(logged.output), 1)
            self.assertNotIn('fixture private text', logged.output[0])

    def test_reservation_loader_skips_bad_rows_and_rejects_oversized_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'reservations.json'
            self.store = self.make_persistent_store(path)
            self.register()
            [valid] = json.loads(path.read_text())
            another = dict(valid, identity=['%12', *valid['identity'][1:]], main='yes')
            path.write_text(json.dumps([None, dict(valid, pid=True), another, valid]))
            with patch.object(bridge, 'process_alive', return_value=True) as alive:
                restored = self.make_persistent_store(path)
                alive.assert_called_once_with(456, 'hook-start')
            self.assertTrue(restored.has_request(ENTRY))
            self.assertFalse(restored.held('%12'))
            path.write_text(json.dumps([valid] * (bridge.MAX_PENDING + 1)))
            with self.assertLogs(bridge.__name__, 'WARNING'):
                self.assertFalse(self.make_persistent_store(path).has_request(ENTRY))
            path.write_text(' ' * (bridge.MAX_RESERVATION_BYTES + 1))
            with self.assertLogs(bridge.__name__, 'WARNING'):
                self.assertFalse(self.make_persistent_store(path).has_request(ENTRY))
            with patch.object(Path, 'open', side_effect=PermissionError('fixture unreadable')), \
                    self.assertLogs(bridge.__name__, 'WARNING'):
                self.assertFalse(self.make_persistent_store(path).has_request(ENTRY))

    def test_failed_reservation_write_refuses_registration(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'reservations.json'
            self.store = self.make_persistent_store(path)
            epoch = self.store.epoch(ENTRY['id'])
            with patch.object(os, 'replace', side_effect=OSError('fixture write failed')), \
                    self.assertRaises(bridge.Conflict):
                self.register()
            self.assertFalse(self.store.has_request(ENTRY))
            self.assertEqual(self.store.epoch(ENTRY['id']), epoch)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_failed_retirement_write_retries_on_next_change(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'reservations.json'
            self.store = self.make_persistent_store(path)
            self.register()
            before = path.read_text()
            with patch.object(os, 'replace', side_effect=OSError('fixture write failed')), \
                    self.assertLogs(bridge.__name__, 'WARNING'):
                self.settle_hooks(ENTRY)
            self.assertFalse(self.store.has_request(ENTRY))
            self.assertEqual(path.read_text(), before)
            with patch.object(bridge, 'process_alive', return_value=False):
                stale = self.make_persistent_store(path)
                self.now += bridge.SETTLE_SECONDS  # A stale row costs one settle period after a boot, never more.
                stale.sample_epoch(ENTRY)
                self.assertFalse(stale.has_request(ENTRY))
            path.write_text(before)
            self.register(entry=dict(ENTRY, id='%12'))
            [row] = json.loads(path.read_text())
            self.assertEqual(row['identity'][0], '%12')

    def test_hook_retire_ack_keeps_live_process_reserved(self):
        handle = self.register()
        with self.assertRaisesRegex(bridge.ScreenReplyBlocked, 'Answer on the Tether card'), bridge.screen_reply(ENTRY):
            self.fail('A held pane accepted a write')
        self.answer(handle, 'allow')
        with self.assertRaisesRegex(bridge.ScreenReplyBlocked, 'applying the answer'), bridge.screen_reply(ENTRY):
            self.fail('A held pane accepted a write')
        self.assertEqual(self.store.poll(ENTRY, handle)['state'], 'answered')
        epoch = self.store.epoch(ENTRY['id'])
        for _ in range(2):
            self.assertEqual(self.store.retire(ENTRY, handle), {'state': 'retired'})
        self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'retired'})
        self.assert_blocked()
        native = {'state': 'Approval', 'approval': {'id': 'native'}}
        self.assertEqual(self.sampled_status(native)['holdEpoch'], epoch)
        self.alive.return_value = False
        # The hook is gone, but Claude may not have redrawn yet: the pane and the epoch hold for the settle time.
        self.assert_blocked()
        self.now += bridge.SETTLE_SECONDS - .01
        self.assert_blocked()
        self.assertEqual(self.sampled_status(native)['holdEpoch'], epoch)
        signature = server.change_signature(ENTRY)
        self.now += .01
        # An open stream sees the release without a status read, so the page gets the new epoch.
        self.assertNotEqual(server.change_signature(ENTRY), signature)
        self.assertNotEqual(self.store.epoch(ENTRY['id']), epoch)
        fresh = self.sampled_status(native)['holdEpoch']
        self.assertNotEqual(fresh, epoch)
        with self.assertRaises(bridge.HoldEpochChanged), server.screen_write(ENTRY, {'holdEpoch': epoch}):
            self.fail('Accepted the stale screen')
        with server.screen_write(ENTRY, {'holdEpoch': fresh}):
            pass

    def test_unanswered_hook_keeps_reservation_at_retire(self):
        handle = self.register()
        before = self.store.epoch(ENTRY['id'])
        self.assertEqual(self.store.retire(ENTRY, handle), {'state': 'retired'})
        self.assertEqual(self.store.retire(ENTRY, handle), {'state': 'retired'})
        self.assert_blocked()
        self.assertEqual(self.store.epoch(ENTRY['id']), before)
        self.settle_hooks(ENTRY)
        fresh = self.store.epoch(ENTRY['id'])
        self.assertNotEqual(fresh, before)
        with server.screen_write(ENTRY, {'holdEpoch': fresh}):
            pass

    def test_answered_lease_cancels_delivery_but_keeps_reservation(self):
        handle = self.register()
        self.answer(handle, 'allow')
        self.now += bridge.LEASE_SECONDS
        self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'retired'})
        self.assert_blocked()
        with self.assertRaises(bridge.Conflict):
            self.store.retire(ENTRY, handle)
        self.alive.return_value = False
        self.assert_blocked()
        self.now += bridge.SETTLE_SECONDS
        with bridge.screen_reply(ENTRY):
            pass

    def test_closing_counts_against_the_hold_limit(self):
        with patch.object(bridge, 'MAX_PER_PANE', 1), patch.object(bridge, 'MAX_PENDING', 1):
            handle = self.register()
            self.answer(handle, 'allow')
            self.store.retire(ENTRY, handle)
            with self.assertRaises(bridge.Conflict):
                self.register()

    def test_fresh_and_restarted_stores_require_epoch(self):
        missing = 'Tether changed since this screen was shown. Reload the page, then try again.'
        for stage in ('fresh', 'restarted'):
            with self.subTest(stage=stage), patch.object(server, 'verify'), patch.object(server.subprocess, 'run') as run:
                if stage == 'restarted':
                    handle = self.register()
                    self.answer(handle, 'allow')
                    before = self.store.epoch(ENTRY['id'])
                    self.store = bridge.Pending()
                    self.assertEqual(self.post('/mobile/api/key', {'key': 'Enter', 'screenPrompt': SCREEN, 'holdEpoch': before})[0], 409)
                self.assertEqual(self.post('/mobile/api/key', {'key': 'Enter', 'screenPrompt': SCREEN}), (409, {'error': missing, 'hold': True}))
                run.assert_not_called()

    def test_nested_reservation_checks_the_nested_epoch(self):
        epoch = self.store.epoch(ENTRY['id'])
        with bridge.screen_reply(ENTRY):
            with self.assertRaises(bridge.HoldEpochChanged), server.screen_write(ENTRY, {}):
                self.fail('Accepted a missing nested epoch')
            with server.screen_write(ENTRY, {'holdEpoch': epoch}):
                with self.assertRaises(bridge.Conflict):
                    self.register()
            with self.assertRaises(bridge.Conflict):
                self.register()

    def test_answered_and_closing_hide_native_prompts_and_push(self):
        for prompt, choice in ((BASH, 'deny'), (PLAN, 'revise'), (fixture('subagent-bash'), 'deny')):
            with self.subTest(choice=choice, agent=prompt.get('agent_id')):
                handle = self.register(prompt)
                self.assertEqual(self.post(bridge.ANSWER_PATH, dict(handle, requestId='tap', choice=choice))[0], 200)
                for phase in ('answered', 'closing'):
                    with self.subTest(phase=phase):
                        if phase == 'closing':
                            self.store.retire(ENTRY, handle)
                        for state in ('Approval', 'Input needed'):
                            native = dict(state=state, approval={'id': 'old'}, plan={'id': 'old'},
                                          attention={'id': 'old'}, heads_up={'text': 'old'})
                            status = self.sampled_status(native)
                            self.assertEqual(status['state'], 'Working')
                            for key in ('approval', 'plan', 'attention', 'heads_up'):
                                self.assertIsNone(status[key], key)
                            notify = Mock()
                            push.Notifier(notify, settle=0, clock=lambda: self.now).observe(ENTRY, status)
                            notify.assert_not_called()
                self.settle_hooks(ENTRY)

    def test_mode_reserves_before_the_first_footer_read(self):
        def footer_read(*_, **__):
            with self.assertRaises(bridge.Conflict):
                self.register()
            return ''

        def set_mode(read, write, _, **kwargs):
            read()
            write()
            return {'mode': 'default'}

        with patch.object(server, 'verify'), patch.object(server, 'capture', side_effect=footer_read), \
                patch.object(server.footer, 'set_mode', side_effect=set_mode), patch.object(server.subprocess, 'run') as run:
            body = {'mode': 'default', 'holdEpoch': self.store.epoch(ENTRY['id'])}
            self.assertEqual(self.post('/mobile/api/mode', body)[0], 200)
            self.assertEqual(run.call_args.args[0][1:], ['send-keys', '-t', ENTRY['id'], 'BTab'])

    def test_screen_routes_hold_missing_and_current_epoch(self):
        routes = [
            ('key', {'key': 'Enter', 'screenPrompt': SCREEN}, server.subprocess, 'run'),
            ('key', {'key': 'f', 'screenPrompt': SCREEN}, server.subprocess, 'run'),
            ('key', {'key': 'Escape', 'stop': True}, terminal_input, 'stop_turn'),
            ('key', {'key': '1', 'card': True, 'screenPrompt': SCREEN}, server, 'card_key'),
            ('approval', {'approval': 'visible', 'choice': 1}, server, 'respond_approval'),
            ('menu', {'choice': 2, 'revision': 'a' * 64, 'answer': 'Custom'}, server, 'menu_choose'),
            ('pick', {'row': 1, 'then': 'Space', 'screenPrompt': SCREEN}, server, 'picker_choose'),
            ('dialog', {'action': 'key', 'key': 'Enter', 'screenPrompt': SCREEN}, claude_dialog, 'act'),
            ('type', {'text': 'code', 'enter': True, 'login_url': 'https://claude.example/code'}, server, 'type_text'),
            ('mode', {'mode': 'default'}, server.footer, 'set_mode'),
            ('model', {'model': 'opus', 'label': 'Opus'}, server.model_picker, 'apply'),
            ('model-options', {}, server.model_picker, 'options'),
            ('unqueue', {}, server, 'unqueue'),
            ('clear-draft', {}, server, 'terminal_clear_draft'),
            ('subagent-stop', {'id': 'test'}, server.subagent_stop, 'stop'),
            ('task-tree/answer', {'pane': ENTRY['id'], 'digest': 'a' * 64, 'choice': 1}, server.task_tree_answer, 'answer'),
            ('rename', {'pane': ENTRY['id'], 'name': 'Fixture'}, server, 'rename_agent'),
            ('pane-name', {'pane': ENTRY['id'], 'name': 'Fixture'}, server, 'rename_agent'),
        ]
        tree = Mock(fields={ENTRY['id']: {}}, bound=Mock(return_value=ENTRY))
        phase_bodies = (
            ('held', {}, 409), ('missing', {}, 409),
            ('current', {'holdEpoch': self.store.epoch(ENTRY['id'])}, 200),
        )
        for phase, epoch, expected in phase_bodies:
            hold = self.register() if phase == 'held' else None
            if phase == 'current':
                epoch = {'holdEpoch': self.store.epoch(ENTRY['id'])}
            for route, body, module, target in routes:
                with self.subTest(route=route, body=body, phase=phase), contextlib.ExitStack() as stack:
                    for obj, name, value in (
                        (server, 'verify', None), (server, 'task_user_delivery', None),
                        (server.delegate, 'source_title', 'Fixture'), (server.side_question, 'open_on', True),
                        (server, 'live_task_tree', tree), (server.undo, 'session_of', None),
                        (server.undo, 'name_state', None), (server.undo, 'record_pane_name', None),
                        (server, 'name_in_tmux', None), (server.subprocess, 'run', Mock(returncode=0)),
                        (server.attention.STORE, 'clear', None),
                        (server.model_picker, 'reads_terminal', True),  # only then does model-options touch the screen
                    ):
                        stack.enter_context(patch.object(obj, name, return_value=value))
                    result = 'draft' if target in ('rename_agent', 'unqueue') else {}
                    write = stack.enter_context(patch.object(module, target, return_value=result))
                    status, payload = self.post('/mobile/api/' + route, dict(body, **epoch))
                    self.assertEqual(status, expected, payload)
                    self.assertEqual(payload.get('hold', False), expected == 409)
                    self.assertEqual(write.call_count, int(expected == 200))
            if hold:
                self.store.retire(ENTRY, hold)
                self.settle_hooks(ENTRY)

    def test_prompt_action_resolves_under_the_same_guard(self):
        panel = dict(promptId='panel', expectedRevision='revision', actionId='close', requestId='id')

        def perform(body, choose):
            choose(body['session'])
            write()
            return 200, {'accepted': True}

        with patch.object(server.prompt_actions.ledger, 'perform', side_effect=perform):
            hold = self.register()
            write = Mock()
            self.assertEqual(self.post('/mobile/api/prompt-action', panel)[0], 409)
            self.store.retire(ENTRY, hold)
            self.settle_hooks(ENTRY)
            self.assertEqual(self.post('/mobile/api/prompt-action', panel)[0], 409)
            write.assert_not_called()
            self.assertEqual(self.post('/mobile/api/prompt-action',
                                      dict(panel, holdEpoch=self.store.epoch(ENTRY['id'])))[0], 200)
            write.assert_called_once()

    def test_message_and_review_do_not_write_under_hold(self):
        self.register()
        with patch.object(server, 'live_status', return_value={'state': 'Idle'}), \
                patch.object(server, 'agent_folder', return_value='/fixture'), \
                patch.object(server.continuations, 'prepare', side_effect=lambda _, message: (message, None)), \
                patch.object(server, 'terminal_submit') as submit, \
                patch.object(server, 'stash_quiet_draft') as stash:
            self.assertEqual(self.post('/mobile/api/message', {'message': 'hello'}),
                             (409, {'error': str(bridge.ScreenReplyBlocked()), 'hold': True}))
            with self.assertRaises(bridge.ScreenReplyBlocked):
                server.review_send(ENTRY, 'review')
            stash.assert_not_called()
            submit.assert_not_called()

    def test_push_approval_carries_the_screen_epoch_when_present(self):
        sent = Mock()
        status = dict(state='Approval', approval=dict(id='native', actionable=True,
                                                     options=[{'text': 'Yes'}, {'text': 'No'}]))
        for epoch in ('boot:1', None):
            with self.subTest(epoch=epoch):
                sample = dict(status, holdEpoch=epoch) if epoch else status
                push.Notifier(sent, settle=0, clock=lambda: self.now).observe(ENTRY, sample)
                payload = sent.call_args.args[0]
                self.assertEqual(payload['approval'], 'native')
                self.assertEqual(payload['thread'], ENTRY['thread'])
                self.assertEqual(payload.get('holdEpoch'), epoch)
                self.assertEqual('holdEpoch' in payload, bool(epoch))


@unittest.skipUnless(sys.platform == 'linux', 'uses waitid WNOWAIT and /proc')
class ProcessGuardTests(unittest.TestCase):
    def test_live_reused_and_zombie_processes(self):
        with subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE) as child:
            started = agents.process_start(child.pid)
            self.assertTrue(bridge.process_alive(child.pid, started))
            self.assertFalse(bridge.process_alive(child.pid, str(int(started) + 1)))
            child.stdin.close()
            exited = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
            self.assertEqual(exited.si_code, os.CLD_EXITED)
            self.assertFalse(bridge.process_alive(child.pid, started))

    def test_real_hook_holds_through_retire_ack_and_sigkill(self):
        class QuietHandler(server.Handler):
            def log_message(self, *_):
                pass

        script = """
import ask_bridge
import json
import sys
settings = ask_bridge.install_settings()
send = ask_bridge.hook_request(settings, wall_clock=lambda: 1000)

def request(body):
    reply = send(body)
    if body['action'] in ('register', 'retire'):
        print(body['action'], flush=True)
        sys.stdin.readline()
    return reply

result = ask_bridge.hook(json.loads(sys.argv[1]), request=request, clock=lambda: 0)
print(json.dumps(result), flush=True)
"""
        for end in ('ack', 'kill'):
            with self.subTest(end=end), tempfile.TemporaryDirectory() as folder, \
                    ThreadingHTTPServer(('127.0.0.1', 0), QuietHandler) as httpd, contextlib.ExitStack() as stack:
                root = Path(folder)
                token = root / 'token'
                token.write_text('isolated-test-token')
                state = root / 'install.json'
                state.write_text(json.dumps({'options': {'ask_bridge': True, 'port': httpd.server_port}}))
                mono = [1000]
                store = bridge.Pending(clock=lambda: 1000, monotonic=lambda: mono[0],
                                       lifecycle=lambda _: ([], 0, 1000))
                entry = dict(ENTRY, owner_pid=os.getpid())
                for obj, key, value in (
                    (bridge, 'pending', store), (bridge, 'enabled', Mock(return_value=True)),
                    (server, 'choose', Mock(return_value=entry)), (bridge, 'verify_entry', Mock(return_value=SOCKET)),
                    (auth, 'TOKEN_FILE', token), (auth, 'MODE', 'token'), (auth.time, 'time', Mock(return_value=1000)),
                    (paths, 'CLAUDE', root), (server.claude_hooks, 'completion_hooks_configured', Mock(return_value=True)),
                ):
                    stack.enter_context(patch.object(obj, key, value))
                env = dict(os.environ, MOBILE_TMUX_HOME=folder, MOBILE_TMUX_CONFIG=folder,
                           MOBILE_TMUX_PORT=str(httpd.server_port), TETHER_INSTALL_STATE=str(state),
                           TMUX_PANE=entry['id'], TMUX=SOCKET + ',0,0')
                worker = threading.Thread(target=httpd.serve_forever)
                worker.start()
                stack.callback(worker.join)
                stack.callback(httpd.shutdown)
                # cwd: the child imports ask_bridge from the server folder, also when the suite runs from the root.
                with subprocess.Popen([sys.executable, '-c', script, json.dumps(BASH)], env=env,
                                      cwd=Path(__file__).resolve().parent,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
                    try:
                        self.assertEqual(child.stdout.readline().strip(), 'register')
                        card = store.attention(entry)
                        handle = {key: card[key] for key in ('id', 'nonce')}
                        store.answer(entry, dict(handle, choice='allow', requestId='answer'))
                        epoch = store.epoch(entry['id'])
                        if end == 'ack':
                            child.stdin.write('\n')
                            child.stdin.flush()
                            self.assertEqual(child.stdout.readline().strip(), 'retire')
                            with self.assertRaises(bridge.ScreenReplyBlocked), bridge.screen_reply(entry):
                                self.fail('The hook can still print')
                            child.stdin.write('\n')
                            child.stdin.flush()
                            self.assertEqual(json.loads(child.stdout.readline())['hookSpecificOutput']['decision'],
                                             {'behavior': 'allow'})
                        else:
                            child.send_signal(signal.SIGKILL)
                        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
                        with self.assertRaises(bridge.ScreenReplyBlocked), bridge.screen_reply(entry):
                            self.fail('Claude may not have redrawn yet')
                        mono[0] += bridge.SETTLE_SECONDS
                        with bridge.screen_reply(entry):
                            self.assertNotEqual(store.epoch(entry['id']), epoch)
                    finally:
                        if child.poll() is None:
                            child.kill()


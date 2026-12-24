"""Unit tests for write_auth: HMAC read-back tokens, stale targets, idempotent receipts, and record route."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPMessage
import io
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

import command_history
import file_lock
import paths
import write_auth


class MockHandler:
    """Minimal HTTP handler stub matching server.Handler's respond/headers/rfile contract."""

    def __init__(self, path, payload=None, headers=None, method='POST'):
        self.path = path
        self.command = method
        raw = b'' if payload is None else (payload if isinstance(payload, bytes) else json.dumps(payload).encode('utf-8'))
        self.rfile = io.BytesIO(raw)
        self.headers = HTTPMessage()
        if payload is not None:
            self.headers['Content-Length'] = str(len(raw))
        for key, value in (headers or {}).items():
            self.headers[key] = value
        self.responses = []

    def respond(self, status, body, content_type='application/json'):
        self.responses.append((status, body, content_type))

    @property
    def last_response(self):
        assert len(self.responses) == 1, f'Expected 1 response, got {len(self.responses)}'
        status, body, _ = self.responses[0]
        return status, body


class WriteAuthFixture(unittest.TestCase):
    def setUp(self):
        write_auth.reset_state()
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CONFIG', self.root / 'config'))
        self.enterContext(patch.object(paths, 'CACHE', self.root / 'cache'))
        self.enterContext(patch.object(file_lock, '_SKIP', set()))
        self.enterContext(patch.object(file_lock, '_WARNED', set()))

    def tearDown(self):
        write_auth.reset_state()


class ConstantsAndRoutesTests(WriteAuthFixture):
    def test_exported_constants_and_handles(self):
        self.assertEqual(write_auth.PREFIX, '/mobile/api/command/')
        self.assertEqual(write_auth.CONFIRM_PATH, '/mobile/api/command/confirm')
        self.assertEqual(write_auth.RECEIPT_PATH, '/mobile/api/command/receipt')
        self.assertEqual(write_auth.RECORD_PATH, '/mobile/api/command/record')
        self.assertEqual(write_auth.TOKEN_TTL, 120)
        self.assertEqual(write_auth.RECEIPT_TTL, 600)
        self.assertEqual(write_auth.MAX_RECEIPTS, 500)
        self.assertEqual(write_auth.StaleTarget.status, 409)

        self.assertTrue(write_auth.handles(write_auth.CONFIRM_PATH))
        self.assertTrue(write_auth.handles(write_auth.RECEIPT_PATH))
        self.assertTrue(write_auth.handles(write_auth.RECEIPT_PATH + '?op=op-12345678'))
        self.assertTrue(write_auth.handles(write_auth.RECORD_PATH))
        self.assertFalse(write_auth.handles('/mobile/api/command/other'))
        self.assertFalse(write_auth.handles('/mobile/api/command-history'))
        self.assertFalse(write_auth.handles(None))


class ConfirmTokenTests(WriteAuthFixture):
    def full_binding(self):
        return {
            'pane': '%12',
            'thread': 'thread-abc-123',
            'hold_epoch': 'boot1:4',
            'ask_id': 'a1b2c3d4e5f6',
            'approval_id': 'appr-999',
            'revision': 'rev-7',
            'choice': 'allow_once',
            'text': 'Run the unit tests.',
            'kind': 'approval',
            'task_id': 'task-42',
        }

    def test_issue_and_verify_happy_path_and_none_normalization(self):
        binding = self.full_binding()
        issued = write_auth.issue_token(binding, now=1000)
        self.assertEqual(issued['expires'], 1120.0)
        self.assertEqual(issued['binding'], binding)
        self.assertTrue(issued['token'].startswith('v1.'))

        # Mutating returned binding must not alter stored binding.
        issued['binding']['text'] = 'mutated'

        verified = write_auth.verify_and_consume(issued['token'], binding, now=1119.9)
        self.assertEqual(verified, binding)

        # None values are normalized away equivalently to omitted keys.
        issued2 = write_auth.issue_token({'pane': '%1', 'kind': 'send', 'ask_id': None}, now=2000)
        self.assertEqual(issued2['binding'], {'pane': '%1', 'kind': 'send'})
        verified2 = write_auth.verify_and_consume(
            issued2['token'], {'pane': '%1', 'kind': 'send', 'thread': None}, now=2010
        )
        self.assertEqual(verified2, {'pane': '%1', 'kind': 'send'})

    def test_token_expiry_rejected_with_409(self):
        binding = {'pane': '%5', 'thread': 't1', 'kind': 'send', 'text': 'Ship it'}
        issued = write_auth.issue_token(binding, now=5000)

        with self.assertRaises(write_auth.ConfirmError) as ctx:
            write_auth.verify_and_consume(issued['token'], binding, now=5000 + write_auth.TOKEN_TTL)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.reason, 'expired')

        # Even well past expiry (after pruning), still rejected as expired.
        with self.assertRaises(write_auth.ConfirmError) as ctx2:
            write_auth.verify_and_consume(issued['token'], binding, now=9000)
        self.assertEqual(ctx2.exception.status, 409)
        self.assertEqual(ctx2.exception.reason, 'expired')

    def test_replay_rejected_with_409(self):
        binding = {'pane': '%5', 'thread': 't1', 'kind': 'approval', 'approval_id': 'ap-1', 'choice': 'approve'}
        issued = write_auth.issue_token(binding, now=1000)
        self.assertEqual(write_auth.verify_and_consume(issued['token'], binding, now=1010), binding)

        with self.assertRaises(write_auth.ConfirmError) as ctx:
            write_auth.verify_and_consume(issued['token'], binding, now=1015)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.reason, 'replayed')

    def test_concurrent_replay_allows_exactly_one_consumer(self):
        binding = {'pane': '%9', 'thread': 't9', 'kind': 'send', 'text': 'Once only'}
        issued = write_auth.issue_token(binding, now=1000)

        def attempt(_):
            try:
                write_auth.verify_and_consume(issued['token'], binding, now=1005)
                return 'ok'
            except write_auth.ConfirmError as exc:
                return exc.status

        with ThreadPoolExecutor(max_workers=12) as pool:
            outcomes = list(pool.map(attempt, range(24)))

        self.assertEqual(outcomes.count('ok'), 1)
        self.assertEqual(outcomes.count(409), 23)

    def test_bad_signature_and_tampered_token_parts_rejected(self):
        binding = {'pane': '%3', 'thread': 't3', 'kind': 'send', 'text': 'Hello'}
        issued = write_auth.issue_token(binding, now=1000)
        version, nonce, expires_ms, sig = issued['token'].split('.')

        # Flip last char of signature
        flipped_sig = sig[:-1] + ('A' if sig[-1] != 'A' else 'B')
        for bad_token in (
            f'{version}.{nonce}.{expires_ms}.{flipped_sig}',
            f'{version}.{nonce}.{int(expires_ms) + 60000}.{sig}',
            f'{version}.{"z" * 24}.{expires_ms}.{sig}',
            f'{version}.{nonce}.{expires_ms}.forgedsig',
        ):
            with self.subTest(bad_token=bad_token), self.assertRaises(write_auth.ConfirmError) as ctx:
                write_auth.verify_and_consume(bad_token, binding, now=1005)
            self.assertEqual(ctx.exception.status, 403)
            self.assertEqual(ctx.exception.reason, 'bad_signature')

        # Valid token must still work because bad signature attempts did not consume it.
        self.assertEqual(write_auth.verify_and_consume(issued['token'], binding, now=1005), binding)

        # Bad signature on an already-consumed nonce still fails with 403.
        with self.assertRaises(write_auth.ConfirmError) as ctx:
            write_auth.verify_and_consume(f'{version}.{nonce}.{expires_ms}.{flipped_sig}', binding, now=1006)
        self.assertEqual(ctx.exception.status, 403)

    def test_malformed_token_and_invalid_binding_rejected_with_400(self):
        binding = {'pane': '%1', 'kind': 'send'}
        for bad in (None, '', 'not-a-token', 'v2.abc.123.def', 'v1.short.123.sig', 'v1.' + 'a' * 24 + '.abc.sig'):
            with self.subTest(bad=bad), self.assertRaises(write_auth.ConfirmError) as ctx:
                write_auth.verify_and_consume(bad, binding, now=1000)
            self.assertEqual(ctx.exception.status, 400)

        for bad_binding in (
            None,
            [],
            {},
            {'pane': None},
            {'pane': '%1', 'unknown_field': 'x'},
            {'pane': 123},
            {'revision': True},
            {'choice': False},
            {'text': 'x' * 4001},
            {'pane': '%1\0evil'},
        ):
            with self.subTest(bad_binding=bad_binding), self.assertRaises(write_auth.ConfirmError) as ctx:
                write_auth.issue_token(bad_binding, now=1000)
            self.assertEqual(ctx.exception.status, 400)

    def test_every_binding_field_tamper_rejected_with_409(self):
        original = self.full_binding()
        for field in write_auth.BINDING_FIELDS:
            with self.subTest(field=field):
                issued = write_auth.issue_token(original, now=1000)
                tampered = dict(original)
                tampered[field] = original[field] + '-tampered'
                with self.assertRaises(write_auth.ConfirmError) as ctx:
                    write_auth.verify_and_consume(issued['token'], tampered, now=1005)
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(ctx.exception.reason, 'binding_mismatch')

        # Adding or dropping a binding field must also be rejected.
        issued_small = write_auth.issue_token({'pane': '%1', 'text': 'ok'}, now=1000)
        for mismatched in ({'pane': '%1'}, {'pane': '%1', 'text': 'ok', 'choice': 'yes'}):
            with self.subTest(mismatched=mismatched), self.assertRaises(write_auth.ConfirmError) as ctx:
                write_auth.verify_and_consume(issued_small['token'], mismatched, now=1005)
            self.assertEqual(ctx.exception.status, 409)

    def test_int_binding_fields_do_not_collide_with_strings(self):
        issued = write_auth.issue_token({'pane': '%1', 'revision': 3, 'hold_epoch': 2, 'choice': 1}, now=1000)
        with self.assertRaises(write_auth.ConfirmError) as ctx:
            write_auth.verify_and_consume(
                issued['token'], {'pane': '%1', 'revision': '3', 'hold_epoch': 2, 'choice': 1}, now=1005
            )
        self.assertEqual(ctx.exception.status, 409)
        verified = write_auth.verify_and_consume(
            issued['token'], {'pane': '%1', 'revision': 3, 'hold_epoch': 2, 'choice': 1}, now=1005
        )
        self.assertEqual(verified['revision'], 3)


class StaleTargetIdentityTests(WriteAuthFixture):
    def live_entry(self, **overrides):
        base = {
            'id': '%4',
            'thread': 'conv-1234',
            'sleeping': None,
            'state': 'Waiting',
            'holdEpoch': 'boot9:3',
            'ask': {'id': 'abcdef012345', 'kind': 'reply'},
            'approval': {'id': 'appr-xyz', 'actionable': True},
        }
        base.update(overrides)
        return base

    def test_matching_identity_passes_and_returns_entry(self):
        entry = self.live_entry()
        result = write_auth.check_identity(
            entry,
            thread='conv-1234',
            hold_epoch='boot9:3',
            ask_id='abcdef012345',
            approval_id='appr-xyz',
        )
        self.assertIs(result, entry)

        # Also supports snake_case direct fields and nested status dicts.
        alt = {
            'id': '%7',
            'thread': 'conv-7',
            'hold_epoch': 5,
            'ask_id': 'ask-7',
            'approval_id': 'appr-7',
        }
        self.assertIs(
            write_auth.check_identity(alt, thread='conv-7', hold_epoch=5, ask_id='ask-7', approval_id='appr-7'),
            alt,
        )
        nested = {
            'id': '%8',
            'thread': 'conv-8',
            'status': {'holdEpoch': 'b:1', 'ask': {'id': 'ask-8'}, 'approval': {'approval_id': 'acp-8'}},
        }
        self.assertIs(
            write_auth.check_identity(nested, thread='conv-8', hold_epoch='b:1', ask_id='ask-8', approval_id='acp-8'),
            nested,
        )
        fallback_epoch = {'id': '%9', 'thread': 'conv-9', 'hold_epoch': None, 'holdEpoch': 'b:9'}
        self.assertIs(write_auth.check_identity(fallback_epoch, thread='conv-9', hold_epoch='b:9'), fallback_epoch)

    def test_missing_or_sleeping_pane_raises_409_without_fallback(self):
        for bad_entry, expected_reason in (
            (None, 'missing_target'),
            ('not-a-dict', 'missing_target'),
            (self.live_entry(sleeping=True), 'sleeping'),
            (self.live_entry(sleeping={'agent': 'claude', 'thread': 'conv-1234'}), 'sleeping'),
            (self.live_entry(state='Sleeping'), 'sleeping'),
            (self.live_entry(state='sleeping'), 'sleeping'),
            (self.live_entry(state='Asleep'), 'sleeping'),
            (self.live_entry(state='asleep'), 'sleeping'),
            (self.live_entry(state='  ASLEEP  '), 'sleeping'),
            (self.live_entry(state='  sleeping\n'), 'sleeping'),
        ):
            with self.subTest(bad_entry=bad_entry), self.assertRaises(write_auth.StaleTarget) as ctx:
                write_auth.check_identity(bad_entry, thread='conv-1234')
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.reason, expected_reason)
            self.assertTrue(str(ctx.exception))

    def test_stale_thread_hold_epoch_ask_and_approval_raise_409(self):
        cases = (
            ('thread_mismatch', self.live_entry(thread='conv-other'), {'thread': 'conv-1234'}),
            ('thread_mismatch', self.live_entry(thread=None), {'thread': 'conv-1234'}),
            ('hold_epoch_mismatch', self.live_entry(holdEpoch='boot9:4'), {'hold_epoch': 'boot9:3'}),
            ('hold_epoch_mismatch', {'id': '%4', 'thread': 'conv-1234'}, {'hold_epoch': 'boot9:3'}),
            ('hold_epoch_mismatch', self.live_entry(hold_epoch=1), {'hold_epoch': True}),
            ('ask_mismatch', self.live_entry(ask={'id': '000000000000'}), {'ask_id': 'abcdef012345'}),
            ('ask_mismatch', self.live_entry(ask=None), {'ask_id': 'abcdef012345'}),
            ('approval_mismatch', self.live_entry(approval={'id': 'appr-other'}), {'approval_id': 'appr-xyz'}),
            ('approval_mismatch', self.live_entry(approval=None), {'approval_id': 'appr-xyz'}),
        )
        for reason, entry, kwargs in cases:
            with self.subTest(reason=reason, kwargs=kwargs), self.assertRaises(write_auth.StaleTarget) as ctx:
                write_auth.check_identity(entry, **kwargs)
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.reason, reason)


class ReceiptTests(WriteAuthFixture):
    def test_record_get_idempotency_and_defensive_copies(self):
        payload = {'ok': True, 'pane': '%2', 'nested': {'step': 1}}
        first = write_auth.record_receipt('op-12345678', payload, now=1000)
        self.assertEqual(first['op_id'], 'op-12345678')
        self.assertEqual(first['result'], payload)
        self.assertEqual(first['recorded_at'], 1000.0)
        self.assertEqual(first['expires'], 1000.0 + write_auth.RECEIPT_TTL)

        # Mutating caller payload or returned dict cannot mutate stored receipt.
        payload['nested']['step'] = 999
        first['result']['ok'] = False

        # Re-recording same active op_id is idempotent (preserves first receipt).
        second = write_auth.record_receipt('op-12345678', {'ok': False, 'pane': '%9'}, now=1050)
        self.assertEqual(second['result'], {'ok': True, 'pane': '%2', 'nested': {'step': 1}})
        self.assertEqual(second['recorded_at'], 1000.0)

        fetched = write_auth.get_receipt('op-12345678', now=1599.9)
        self.assertEqual(fetched, second)

        # Expires at recorded_at + RECEIPT_TTL.
        self.assertIsNone(write_auth.get_receipt('op-12345678', now=1600.0))

        # After expiry, a new receipt with the same op_id can be recorded.
        renewed = write_auth.record_receipt('op-12345678', {'ok': True, 'retry': 2}, now=1601.0)
        self.assertEqual(renewed['result'], {'ok': True, 'retry': 2})

    def test_receipt_op_id_and_result_validation(self):
        for bad_id in (None, '', 'short7', 'x' * 65, 'bad.id.here', 'has space!', '../etc/passwd'):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ValueError):
                    write_auth.record_receipt(bad_id, {'ok': True}, now=1000)
                with self.assertRaises(ValueError):
                    write_auth.get_receipt(bad_id, now=1000)

        for bad_result in (None, [], 'str', {'bad': float('nan')}):
            with self.subTest(bad_result=type(bad_result)):
                with self.assertRaises(ValueError):
                    write_auth.record_receipt('op-valid-1', bad_result, now=1000)

    def test_oversized_receipt_is_clipped_gracefully(self):
        cases = (
            (
                'op-clip-body1',
                {'ok': True, 'pane': '%2', 'body': 'a' * 20000, 'text': 'b' * 20000},
                ('body', 'text'),
            ),
            (
                'op-clip-nest1',
                {'ok': True, 'pane': '%3', 'result': {'output': 'z' * 25000}},
                (),
            ),
            (
                'op-clip-huge1',
                {'ok': True, 'huge': 'x' * (write_auth.MAX_RECEIPT_BYTES + 100)},
                ('huge',),
            ),
            (
                'op-clip-utf81',
                {'ok': True, 'text': '😀' * 10000},
                ('text',),
            ),
            (
                'op-clip-list1',
                {'ok': True, 'items': list(range(10000))},
                (),
            ),
            (
                'op-clip-keys1',
                {'ok': True, 'op_id': 'op-clip-keys1', **{f'k{i}': i for i in range(5000)}},
                (),
            ),
        )
        for op_id, payload, clipped_keys in cases:
            with self.subTest(op_id=op_id):
                recorded = write_auth.record_receipt(op_id, payload, now=1000)
                encoded = json.dumps(
                    recorded['result'], separators=(',', ':'), ensure_ascii=False, allow_nan=False
                ).encode('utf-8')
                self.assertLessEqual(len(encoded), write_auth.MAX_RECEIPT_BYTES)
                self.assertTrue(recorded['result']['ok'])
                for key in clipped_keys:
                    self.assertTrue(recorded['result'][key].endswith('…'))
                    self.assertLess(len(recorded['result'][key]), len(payload[key]))

        # Nested priority field also clips cleanly with ellipsis.
        nested = write_auth.get_receipt('op-clip-nest1', now=1000)
        self.assertEqual(nested['result']['pane'], '%3')
        self.assertTrue(nested['result']['result']['output'].endswith('…'))

        # finish_op clips oversized results without failing after a terminal write.
        self.assertEqual(write_auth.begin_op('op-clip-fin1', now=1000), ('proceed', None))
        finished = write_auth.finish_op(
            'op-clip-fin1',
            {'ok': True, 'pane': '%8', 'body': 'm' * 30000},
            now=1000,
        )
        self.assertTrue(finished['result']['body'].endswith('…'))
        self.assertEqual(finished['result']['pane'], '%8')
        encoded_fin = json.dumps(
            finished['result'], separators=(',', ':'), ensure_ascii=False, allow_nan=False
        ).encode('utf-8')
        self.assertLessEqual(len(encoded_fin), write_auth.MAX_RECEIPT_BYTES)

    def test_begin_finish_op_concurrent_deduplication_and_timeout(self):
        # Invalid op_id or wait_timeout rejected.
        with self.assertRaises(ValueError):
            write_auth.begin_op('short')
        with self.assertRaises(ValueError):
            write_auth.begin_op('op-valid-1', wait_timeout=-1)

        op_id = 'op-dedup-001'
        self.assertEqual(write_auth.begin_op(op_id, now=1000), ('proceed', None))

        waiter_started = [threading.Event(), threading.Event()]
        waiter_results = [None, None]

        def waiter(idx):
            waiter_started[idx].set()
            waiter_results[idx] = write_auth.begin_op(op_id, now=1000, wait_timeout=5.0)

        threads = [threading.Thread(target=waiter, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for evt in waiter_started:
            self.assertTrue(evt.wait(2.0))
        time.sleep(0.05)
        self.assertEqual(waiter_results, [None, None])

        finished = write_auth.finish_op(op_id, {'ok': True, 'pane': '%4', 'sent': 1}, now=1000)
        for thread in threads:
            thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive())

        for outcome in waiter_results:
            self.assertEqual(outcome, ('replay', finished))

        # Subsequent calls return ('replay', receipt) immediately.
        self.assertEqual(write_auth.begin_op(op_id, now=1005), ('replay', finished))

        # Timeout while still in flight returns ('in_progress', None).
        slow_op = 'op-slow-0001'
        self.assertEqual(write_auth.begin_op(slow_op, now=1000), ('proceed', None))
        self.assertEqual(write_auth.begin_op(slow_op, now=1000, wait_timeout=0.05), ('in_progress', None))
        done = write_auth.finish_op(slow_op, {'ok': True}, now=1000)
        self.assertEqual(write_auth.begin_op(slow_op, now=1000, wait_timeout=0.05), ('replay', done))

    def test_abort_op_unblocks_waiters_and_allows_single_retry_claim(self):
        # Single waiter takes over cleanly after abort_op.
        op_single = 'op-abort-001'
        self.assertEqual(write_auth.begin_op(op_single, now=1000), ('proceed', None))

        started = threading.Event()
        outcome = []

        def single_waiter():
            started.set()
            outcome.append(write_auth.begin_op(op_single, now=1000, wait_timeout=5.0))

        thread = threading.Thread(target=single_waiter)
        thread.start()
        self.assertTrue(started.wait(2.0))
        time.sleep(0.05)
        self.assertEqual(outcome, [])

        write_auth.abort_op(op_single)
        thread.join(timeout=5.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcome, [('proceed', None)])

        saved = write_auth.finish_op(op_single, {'ok': True, 'attempt': 2}, now=1000)
        self.assertEqual(write_auth.begin_op(op_single, now=1000), ('replay', saved))

        # Multiple waiters after abort_op: exactly one proceeds, the other replays its result.
        op_multi = 'op-abort-002'
        self.assertEqual(write_auth.begin_op(op_multi, now=1000), ('proceed', None))
        ready = [threading.Event(), threading.Event()]
        outcomes = [None, None]

        def racing_waiter(idx):
            ready[idx].set()
            state, receipt = write_auth.begin_op(op_multi, now=1000, wait_timeout=5.0)
            if state == 'proceed':
                receipt = write_auth.finish_op(op_multi, {'ok': True, 'winner': idx}, now=1000)
            outcomes[idx] = (state, receipt)

        racers = [threading.Thread(target=racing_waiter, args=(i,)) for i in range(2)]
        for racer in racers:
            racer.start()
        for evt in ready:
            self.assertTrue(evt.wait(2.0))
        time.sleep(0.05)

        write_auth.abort_op(op_multi)
        for racer in racers:
            racer.join(timeout=5.0)
            self.assertFalse(racer.is_alive())

        states = [item[0] for item in outcomes]
        self.assertEqual(sorted(states), ['proceed', 'replay'])
        self.assertEqual(outcomes[0][1], outcomes[1][1])

        # Aborting an absent or non-string op_id is a safe no-op.
        write_auth.abort_op('op-not-present')
        write_auth.abort_op(None)

    def test_receipt_cache_is_bounded_to_max_receipts(self):
        for idx in range(write_auth.MAX_RECEIPTS + 25):
            write_auth.record_receipt(f'op-{idx:06d}', {'n': idx}, now=1000 + idx * 0.01)

        self.assertIsNone(write_auth.get_receipt('op-000000', now=1010))
        self.assertIsNone(write_auth.get_receipt('op-000024', now=1010))
        kept = write_auth.get_receipt('op-000025', now=1010)
        self.assertEqual(kept['result'], {'n': 25})
        newest = write_auth.get_receipt(f'op-{write_auth.MAX_RECEIPTS + 24:06d}', now=1010)
        self.assertEqual(newest['result'], {'n': write_auth.MAX_RECEIPTS + 24})

    def test_receipt_json_persistence_roundtrip_permissions_and_missing_store(self):
        target = self.root / 'cache' / 'command-receipts.json'
        # Loading from a missing store leaves directory untouched.
        self.assertEqual(write_auth.load_receipts(target, now=1000), 0)
        self.assertFalse(target.parent.exists())

        write_auth.record_receipt('op-persist-1', {'ok': True, 'pane': '%1'}, now=1000, persist=True)
        write_auth.record_receipt('op-persist-2', {'ok': True, 'pane': '%2'}, now=1200)
        saved_path = write_auth.save_receipts(now=1200)
        self.assertEqual(saved_path, target)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)

        # Reload into clean memory at now=1650: op-persist-1 expired (1600), op-persist-2 still valid (1800).
        write_auth.reset_state()
        loaded = write_auth.load_receipts(now=1650)
        self.assertEqual(loaded, 1)
        self.assertIsNone(write_auth.get_receipt('op-persist-1', now=1650))
        self.assertEqual(write_auth.get_receipt('op-persist-2', now=1650)['result'], {'ok': True, 'pane': '%2'})

        # Corrupt receipt store raises ValueError.
        target.write_text('{"version": 999}\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            write_auth.load_receipts(target, now=1650)

    def test_receipt_persistence_refuses_symlinks_non_regular_files_and_fsyncs(self):
        write_auth.record_receipt('op-safe-001', {'ok': True, 'pane': '%1'}, now=1000)

        # 1. Symlink parent directory refused for both save and load.
        outside_dir = self.root / 'outside-dir'
        outside_dir.mkdir(mode=0o700)
        link_dir = self.root / 'link-cache'
        os.symlink(outside_dir, link_dir)
        link_target = link_dir / 'command-receipts.json'

        with self.assertRaises(OSError):
            write_auth.save_receipts(link_target, now=1000)
        self.assertEqual(list(outside_dir.iterdir()), [])

        (outside_dir / 'command-receipts.json').write_text('{"version":1,"receipts":[]}\n', encoding='utf-8')
        with self.assertRaises(OSError):
            write_auth.load_receipts(link_target, now=1000)

        # 2. Symlink receipt file refused for both save and load.
        real_dir = self.root / 'real-cache'
        real_dir.mkdir(mode=0o755)
        outside_file = self.root / 'outside-receipts.json'
        outside_file.write_text('{"version":1,"receipts":[]}\n', encoding='utf-8')
        symlink_file = real_dir / 'command-receipts.json'
        os.symlink(outside_file, symlink_file)

        with self.assertRaises(OSError):
            write_auth.save_receipts(symlink_file, now=1000)
        self.assertEqual(outside_file.read_text(encoding='utf-8'), '{"version":1,"receipts":[]}\n')
        with self.assertRaises(OSError):
            write_auth.load_receipts(symlink_file, now=1000)

        # 3. Non-regular file (directory at target path) refused for both save and load.
        symlink_file.unlink()
        symlink_file.mkdir(mode=0o700)
        with self.assertRaises(OSError):
            write_auth.save_receipts(symlink_file, now=1000)
        with self.assertRaises(OSError):
            write_auth.load_receipts(symlink_file, now=1000)
        symlink_file.rmdir()

        # 4. Real save tightens dir to 0o700 and calls os.fsync before os.replace.
        fsync_fds = []
        real_fsync = os.fsync

        def spy_fsync(fd):
            fsync_fds.append(fd)
            return real_fsync(fd)

        with patch.object(os, 'fsync', side_effect=spy_fsync):
            write_auth.save_receipts(symlink_file, now=1000)
        self.assertGreaterEqual(len(fsync_fds), 1)
        self.assertEqual(stat.S_IMODE(real_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(symlink_file.stat().st_mode), 0o600)

        # 5. Oversized receipt file refused by size bound in load_receipts.
        with patch.object(write_auth, 'MAX_RECEIPT_STORE_BYTES', 10):
            with self.assertRaises(ValueError):
                write_auth.load_receipts(symlink_file, now=1000)


class HttpRouteTests(WriteAuthFixture):
    def test_get_receipt_http_found_missing_invalid_and_friday_refused(self):
        write_auth.record_receipt('op-http-01', {'ok': True, 'sent': 1})

        hit = MockHandler(write_auth.RECEIPT_PATH + '?op=op-http-01', method='GET')
        write_auth.get_receipt_http(hit)
        status, body = hit.last_response
        self.assertEqual(status, 200)
        self.assertTrue(body['found'])
        self.assertEqual(body['receipt']['op_id'], 'op-http-01')
        self.assertEqual(body['receipt']['result'], {'ok': True, 'sent': 1})

        miss = MockHandler(write_auth.RECEIPT_PATH + '?op=op-missing1', method='GET')
        write_auth.get(miss)
        self.assertEqual(miss.last_response, (200, {'found': False, 'receipt': None, 'running': False}))

        for bad_path in (
            write_auth.RECEIPT_PATH,
            write_auth.RECEIPT_PATH + '?op=',
            write_auth.RECEIPT_PATH + '?op=short',
            write_auth.RECEIPT_PATH + '?op=bad.char!',
            write_auth.RECEIPT_PATH + '?op=op-http-01&op=op-http-02',
        ):
            handler = MockHandler(bad_path, method='GET')
            write_auth.get_receipt_http(handler)
            self.assertEqual(handler.last_response[0], 400)

        friday = MockHandler(
            write_auth.RECEIPT_PATH + '?op=op-http-01',
            headers={command_history.FRIDAY_HEADER: 'secret'},
            method='GET',
        )
        write_auth.get_receipt_http(friday)
        self.assertEqual(friday.last_response[0], 403)

    def test_post_record_http_appends_typed_and_dictation_and_deduplicates(self):
        typed_body = {
            'id': 'cmd-typed-01',
            'channel': 'typed',
            'text': 'Check password reset form and token expiry logic.',
            'project': 'Tether',
            'route': {'kind': 'send', 'target': 'Main tab', 'pane': '%3'},
            'result': {'status': 'sent'},
        }
        handler = MockHandler(write_auth.RECORD_PATH, typed_body)
        write_auth.post_record_http(handler)
        self.assertEqual(handler.last_response, (200, {'ok': True, 'id': 'cmd-typed-01'}))

        # Duplicate submit with same id is idempotent via command_history.append.
        retry = MockHandler(write_auth.RECORD_PATH, typed_body)
        write_auth.post(retry)
        self.assertEqual(retry.last_response, (200, {'ok': True, 'id': 'cmd-typed-01'}))

        dictation_body = {
            'id': 'cmd-dict-01',
            'channel': 'dictation',
            'source': 'backup recording',
            'text': 'Approve the permission card.',
            'answer': 'Approved.',
            'result': {'status': 'answered', 'reason': 'User confirmed'},
        }
        dict_handler = MockHandler(write_auth.RECORD_PATH, dictation_body)
        write_auth.post_record_http(dict_handler)
        self.assertEqual(dict_handler.last_response, (200, {'ok': True, 'id': 'cmd-dict-01'}))

        entries = command_history.search()['entries']
        self.assertEqual(len(entries), 2)
        by_id = {row['id']: row for row in entries}
        self.assertEqual(by_id['cmd-typed-01']['channel'], 'typed')
        self.assertEqual(by_id['cmd-typed-01']['source'], 'browser speech')
        self.assertEqual(by_id['cmd-dict-01']['channel'], 'dictation')
        self.assertEqual(by_id['cmd-dict-01']['source'], 'backup recording')

    def test_post_record_http_rejects_unknown_fields_invalid_channels_and_secret_payloads(self):
        base = {'id': 'cmd-bad-001', 'channel': 'typed', 'text': 'Check build'}
        bad_payloads = [
            b'{not json',
            [],
            dict(base, unknown='x'),
            dict(base, token='secret-token'),
            dict(base, password='secret'),
            dict(base, cookie='mobile_tmux_session=abc'),
            dict(base, audio='base64-bytes'),
            dict(base, time=123456),
            dict(base, rev='abcdef0123456789'),
            dict(base, channel='conversation'),
            dict(base, channel='voice'),
            dict(base, source='friday'),
            dict(base, id='short'),
            dict(base, text='   '),
            dict(base, route={'secret': 'nope'}),
            dict(base, result={'status': 'bogus'}),
            dict(base, text='Use key ' + 'sk-ant-api03-' + '1234567890abcdefghij123456'),
            dict(base, text='Token ' + 'ghp_' + '1234567890abcdefghij' + '1234567890abcdef'),
            dict(base, text='-----BEGIN ' + 'RSA PRIVATE KEY-----\nMIIE...'),
            dict(base, text='Authorization: Bearer ' + 'supersecrettokenvalue1234567890'),
            dict(base, text='Cookie mobile_tmux_session=' + 'abcdef0123456789'),
            dict(base, answer='X-Tether-Friday: ' + 'my-loopback-secret-token'),
            dict(base, text='data:audio/webm;base64,' + 'GkXfo59ChoEBQveBAULygQRC84EIQoKE'),
            dict(base, route={'target': 'AKIA' + 'IOSFODNN7EXAMPLE'}),
            dict(base, result={'status': 'refused', 'reason': 'xoxb-' + '1234567890-1234567890-abcdef123456'}),
            dict(base, text='Set api_' + 'key=' + 'abcdef1234567890'),
            dict(base, text='Use pass' + 'word=' + 'SuperSecretPassword99'),
            dict(base, text='eyJhbGciOiJIUzI1NiJ9.' + 'eyJzdWIiOiIxMjM0NTY3ODkwIn0.' + 'abc123def4567890'),
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                handler = MockHandler(write_auth.RECORD_PATH, payload)
                write_auth.post_record_http(handler)
                self.assertEqual(handler.last_response[0], 400)

        self.assertEqual(command_history.search()['entries'], [])

        # Friday header is refused with 403.
        friday = MockHandler(write_auth.RECORD_PATH, base, headers={command_history.FRIDAY_HEADER: 'tok'})
        write_auth.post_record_http(friday)
        self.assertEqual(friday.last_response[0], 403)

        # Storage errors map cleanly to 503.
        with patch.object(command_history, 'append', side_effect=OSError('disk full')):
            err_handler = MockHandler(write_auth.RECORD_PATH, base)
            write_auth.post_record_http(err_handler)
            self.assertEqual(err_handler.last_response[0], 503)

    def test_post_confirm_http_issues_token_and_rejects_bad_requests(self):
        binding = {'pane': '%2', 'thread': 't2', 'kind': 'approval', 'approval_id': 'ap-2', 'choice': 'allow'}
        handler = MockHandler(write_auth.CONFIRM_PATH, {'binding': binding})
        write_auth.post(handler)
        status, body = handler.last_response
        self.assertEqual(status, 200)
        self.assertEqual(body['binding'], binding)
        self.assertEqual(write_auth.verify_and_consume(body['token'], binding), binding)

        # Flat binding payload is also accepted.
        flat_handler = MockHandler(write_auth.CONFIRM_PATH, binding)
        write_auth.post_confirm_http(flat_handler)
        flat_status, flat_body = flat_handler.last_response
        self.assertEqual(flat_status, 200)
        self.assertEqual(write_auth.verify_and_consume(flat_body['token'], binding), binding)

        bad = MockHandler(write_auth.CONFIRM_PATH, {'binding': {'pane': '%2', 'evil': '1'}})
        write_auth.post(bad)
        self.assertEqual(bad.last_response[0], 400)

        friday = MockHandler(write_auth.CONFIRM_PATH, {'binding': binding}, headers={command_history.FRIDAY_HEADER: 'tok'})
        write_auth.post_confirm_http(friday)
        self.assertEqual(friday.last_response[0], 403)

        # Unknown routes under get()/post() return 404.
        unknown_get = MockHandler('/mobile/api/command/unknown', method='GET')
        write_auth.get(unknown_get)
        self.assertEqual(unknown_get.last_response[0], 404)

        unknown_post = MockHandler('/mobile/api/command/unknown', {'x': 1}, method='POST')
        write_auth.post(unknown_post)
        self.assertEqual(unknown_post.last_response[0], 404)

    def test_friday_confirm_http_and_authorize_pane_write_b356(self):
        # Browser callers without valid Friday loopback auth are refused.
        browser_handler = MockHandler(write_auth.FRIDAY_CONFIRM_PATH, {'binding': {'pane': '%4', 'kind': 'send', 'text': 'hi'}})
        browser_handler.client_address = ('127.0.0.1', 55122)
        write_auth.friday_confirm_http(browser_handler)
        self.assertEqual(browser_handler.last_response[0], 403)

        # Valid Friday loopback request mints a single-use HMAC confirmation token.
        binding = write_auth.message_binding('%4', 'thr-4', 'Run tests')
        friday_handler = MockHandler(
            write_auth.FRIDAY_CONFIRM_PATH,
            {'binding': binding},
            headers={command_history.FRIDAY_HEADER: 'valid-friday-token'},
        )
        friday_handler.client_address = ('127.0.0.1', 55123)
        with patch.object(command_history, 'friday_token', return_value='valid-friday-token'):
            write_auth.friday_confirm_http(friday_handler)
        self.assertEqual(friday_handler.last_response[0], 200)
        token = friday_handler.last_response[1]['token']

        # Long messages (>4000 chars) still bind deterministically with a digest suffix.
        long_msg = 'x' * 4500
        long_binding = write_auth.message_binding('%4', 'thr-4', long_msg)
        self.assertLessEqual(len(long_binding['text']), 4000)
        self.assertNotEqual(long_binding['text'], write_auth.message_binding('%4', 'thr-4', long_msg + '!')['text'])

        # Backlog send normalizes ref cleanly.
        self.assertEqual(
            write_auth.message_binding('%4', 'thr-4', kind='backlog_send', task_id='#b 12'),
            {'kind': 'backlog_send', 'pane': '%4', 'thread': 'thr-4', 'task_id': 'B12'},
        )

        # Unified authorize_pane_write accepts valid token + live identity, records op_id, and replays cleanly.
        live_entry = {'id': '%4', 'thread': 'thr-4', 'state': 'Idle', 'holdEpoch': 'ep-1'}
        op_id = 'friday_op_12345678'
        res = write_auth.authorize_pane_write(
            live_entry,
            expected_thread='thr-4',
            expected_hold_epoch='ep-1',
            confirm_token=token,
            confirm_binding=binding,
            op_id=op_id,
        )
        self.assertEqual(res['status'], 'proceed')
        self.assertTrue(res['op_claimed'])
        write_auth.finish_op(op_id, {'accepted': True, 'delivery': 'submitted'})

        # Replaying the same op_id returns the saved receipt without consuming another token.
        replay = write_auth.authorize_pane_write(
            live_entry,
            expected_thread='thr-4',
            expected_hold_epoch='ep-1',
            confirm_token=token,
            confirm_binding=binding,
            op_id=op_id,
        )
        self.assertEqual(replay['status'], 'replay')
        self.assertEqual(replay['receipt']['result'], {'accepted': True, 'delivery': 'submitted'})

        # Reusing the consumed token under a fresh op_id is rejected (409) and aborts the op_id cleanly.
        with self.assertRaises(write_auth.ConfirmError) as err:
            write_auth.authorize_pane_write(
                live_entry,
                expected_thread='thr-4',
                confirm_token=token,
                confirm_binding=binding,
                op_id='friday_op_fresh999',
            )
        self.assertEqual(err.exception.reason, 'replayed')
        self.assertIsNone(write_auth.get_receipt('friday_op_fresh999'))

        # Approval binding rejects mismatched decision and stale thread.
        ap_binding = write_auth.approval_binding('%4', 'ap-7', 'approve')
        ap_token = write_auth.issue_token(ap_binding)['token']
        with self.assertRaises(write_auth.StaleTarget):
            write_auth.authorize_pane_write(
                live_entry,
                expected_thread='wrong-thread',
                confirm_token=ap_token,
                confirm_binding=ap_binding,
                op_id='friday_op_stale001',
            )
        with self.assertRaises(write_auth.ConfirmError) as mismatch:
            write_auth.authorize_pane_write(
                live_entry,
                expected_thread='thr-4',
                confirm_token=ap_token,
                confirm_binding=write_auth.approval_binding('%4', 'ap-7', 'deny'),
                op_id='friday_op_baddec01',
            )
        self.assertEqual(mismatch.exception.reason, 'binding_mismatch')


if __name__ == '__main__':
    unittest.main()

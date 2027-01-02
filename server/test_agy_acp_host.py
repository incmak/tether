import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import copy
import fcntl
import io
import json
import os
import pty
import select
import selectors
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock

import acp_jsonrpc
import agy_acp_host
from agy_acp_host import Host, OpError, PeerGate, Refused
import procinfo
from test_acp_jsonrpc import FakeClock, FakePipe, line

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / 'fixtures/antigravity_1.5.30_acp'
PERMISSION = json.loads((FIXTURES / 'permission_command.json').read_text())
SESSION_NEW = json.loads((FIXTURES / 'session_new.json').read_text())['result']
UID = os.getuid()



class FakeGate:
    """A PeerGate that refuses while ``refuse`` is set. ``during`` runs once inside the next verify: the time a real
    check takes reading /proc, in which a signal, a hangup or another request can come."""

    def __init__(self):
        self.refuse = False
        self.refused = set()  # peers refused one by one
        self.during = None
        self.calls = 0
        self.identified = 0
        self.on_identify = None

    def verify(self, peer):
        self.calls += 1
        if self.during is not None:
            during, self.during = self.during, None
            during()
        if self.refuse or peer in self.refused:
            raise Refused('the listener changed')

    def identify(self, sock):
        self.identified += 1
        if self.on_identify is not None:
            self.on_identify()
        return agy_acp_host.Peer(os.getpid(), UID, 0)


class FakeClient:
    def __init__(self, pid=500):
        self.peer = object()
        self.pid = pid
        self.dropped = False
        self.hung = False  # the peer closed its side; requests may still wait unread
        self.subscribed = False
        self.finishing = False
        self.refused = False
        self.verify_at = 0.0
        self.inbuf = bytearray()
        self.outbuf = bytearray()  # stays empty: a fake client gets its lines in got at once
        self.got = []

    def send(self, item):
        json.dumps(item)  # rebuild r2 finding 8: everything a client gets is data
        self.got.append(item)

    def finish(self):
        self.dropped = True

    def drop(self):
        self.dropped = True

    def hung_up(self):
        return self.dropped or self.hung


class Reply:
    """The reply function a Tether request gets. Each request must be answered exactly once."""

    def __init__(self):
        self.calls = []

    def __call__(self, result=None, error=None):
        json.dumps(result)  # rebuild r2 finding 8: a reply carries data only
        self.calls.append((result, error))

    @property
    def done(self):
        return bool(self.calls)

    @property
    def result(self):
        [(result, error)] = self.calls
        if error is not None:
            raise AssertionError(f'the request failed: {error.code}: {error.message}')
        return result

    @property
    def code(self):
        [(result, error)] = self.calls
        if error is None:
            raise AssertionError(f'the request did not fail: {result}')
        return error.code


CANCELLED = {'outcome': {'outcome': 'cancelled'}}
INTERNAL = agy_acp_host.INTERNAL
CALL_ID = PERMISSION['params']['toolCall']['toolCallId']
END_TURN = {'stopReason': 'end_turn'}
BIG = 1 << 30


def make_host(pipe=None, **extra):
    """A host on a fake agy pipe (FakePipe: a set room) and a controlled clock. Nothing runs on another thread.

    Agy's side is the test: ``ask``, ``update`` and ``end_turn`` feed agy frames; ``agy_answers`` answers the
    requests that the start and set_config wait for. The loop step is replaced by one that pumps, lets agy answer,
    and moves the clock, so ``run_until`` never sleeps.
    """
    clock = FakeClock()
    host = Host(cwd='/tmp', pane='%7', agy_argv=['agy'], gate=FakeGate(), runtime_dir='/nonexistent',
                out=io.StringIO(), monotonic=clock, **extra)
    host.pipe = pipe if pipe is not None else FakePipe()
    host._attach(host.pipe.write, host.pipe.close)
    host.mark = 0  # sent() shows the frames after this byte
    host.tether = FakeClient()
    host.session_id = PERMISSION['params']['sessionId']
    host.config_options = copy.deepcopy(SESSION_NEW['configOptions'])
    host.state = 'idle'
    host.replies = {}  # method -> {'result': ...} or {'error': ...}
    host.keep = set()  # config ids that agy keeps at the old value
    host.hold_config = False  # agy does not answer set_config until the test does
    host.answered = set()
    host.kills = []  # each SIGKILL of agy's group (there is no agy process here)
    host._kill_group = lambda: host.kills.append(True)

    def step(timeout):
        host._drain_signals()
        host._pump()
        agy_answers(host)
        clock.now += max(timeout, 0.01)
    host._step = step
    return host


def frames(host, start=0):
    """The whole frames in what agy read. Lines of spaces are a RealPipe's filler."""
    return [json.loads(raw) for raw in bytes(host.pipe.data[start:]).splitlines(keepends=True)
            if raw.endswith(b'\n') and raw.strip()]


def shape(frame):
    if 'method' in frame:
        return ('request' if 'id' in frame else 'notify', frame['method'], frame.get('params'))
    return ('respond', frame['id'], frame.get('result'), frame.get('error'))


def sent(host):
    """The whole frames agy got since the last clear()."""
    return [shape(frame) for frame in frames(host, host.mark)]


def clear(host):
    host._pump()
    assert not host.pipe.tail(), 'a frame is half written'
    host.mark = len(host.pipe.data)


def agy(host, *items):
    """agy writes these frames (in one read when there are several), then the host runs one pump."""
    host.conn.feed(b''.join(line(item) for item in items))
    host._pump()


def agy_reply(host, method, params):
    if method in host.replies:
        return copy.deepcopy(host.replies[method])
    if method == 'session/new':
        return {'result': copy.deepcopy(SESSION_NEW)}
    options = copy.deepcopy(SESSION_NEW['configOptions'])
    if method == 'session/set_config_option' and params['configId'] not in host.keep:
        for option in options:
            if option['id'] == params['configId']:
                option['currentValue'] = params['value']
    return {'result': {'configOptions': options}}


def agy_answers(host):
    """agy answers each request that it has read whole and not answered yet, except session/prompt."""
    for frame in frames(host):
        if 'method' not in frame or 'id' not in frame or frame['id'] in host.answered:
            continue
        if frame['method'] == 'session/prompt' or (host.hold_config and frame['method'] == 'session/set_config_option'):
            continue
        host.answered.add(frame['id'])
        agy(host, {'jsonrpc': '2.0', 'id': frame['id'], **agy_reply(host, frame['method'], frame['params'])})


def call(host, fn, *args, **kw):
    """Run one Tether operation as the loop does, then one pump. Returns its Reply."""
    reply = Reply()
    try:
        result = fn(*args, reply=reply, **kw)
    except OpError as exc:
        reply(error=exc)
    else:
        if result is not agy_acp_host.PENDING:
            reply(result)
    host._pump()
    return reply


def ask(host, rid='1', **change):
    params = copy.deepcopy(PERMISSION['params'])
    params['toolCall'].update(change)
    agy(host, {'jsonrpc': '2.0', 'id': rid, 'method': 'session/request_permission', 'params': params})


def update(host, **fields):
    agy(host, {'jsonrpc': '2.0', 'method': 'session/update',
               'params': {'sessionId': host.session_id, 'update': fields}})


def last_id(host, method):
    return [frame['id'] for frame in frames(host) if frame.get('method') == method][-1]


def end_turn(host, result=END_TURN):
    agy(host, {'jsonrpc': '2.0', 'id': last_id(host, 'session/prompt'), 'result': result})


def go(host, text='ask'):
    return call(host, host.prompt, {'session': host.session_id, 'text': text}, host.tether)


def token(host):
    return host.turn['token']


def answer(host, rid='1', option='allow', client=None):
    return call(host, host.answer, binding(host, rid, option), client or host.tether)


def binding(host, rid='1', option='allow'):
    entry = next(e for r, e in host.pending.items() if r == rid and type(r) is type(rid))
    return {'pane': '%7', 'instance': host.instance, 'session': host.session_id, 'request_id': rid,
            'approval_id': entry['approval_id'], 'tool_call_id': entry['tool_call_id'], 'option_id': option}


def removed(host):
    return [(e['event']['request_id'], e['event']['reason']) for e in host.event_list()
            if e['event']['type'] == 'pending_removed']


def events(host, kind):
    return [e['event'] for e in host.event_list() if e['event']['type'] == kind]


def selected(host):
    return [s for s in sent(host) if s[0] == 'respond' and s[2] and s[2]['outcome']['outcome'] == 'selected']


def config_with(option_id, **change):
    options = copy.deepcopy(SESSION_NEW['configOptions'])
    for option in options:
        if option['id'] == option_id:
            option.update(change)
    return options


class AnswerBindingTest(unittest.TestCase):
    def setUp(self):
        self.host = make_host()
        go(self.host)
        clear(self.host)
        ask(self.host)
        self.good = binding(self.host, option='deny')

    def answer(self, **change):
        return call(self.host, self.host.answer, {**self.good, **change}, self.host.tether)

    def test_pending_is_held_and_not_answered(self):
        self.assertEqual(sent(self.host), [])
        [pending] = self.host.snapshot()['pending']
        self.assertEqual(pending['request_id'], '1')
        self.assertRegex(pending['approval_id'], '^[0-9a-f]{32}$')

    def test_every_binding_field_must_match(self):
        cases = {'pane': '%8', 'instance': 'f' * 32, 'session': 'other', 'request_id': 1, 'approval_id': '0' * 32,
                 'tool_call_id': 'call_other', 'option_id': 'allow_always'}
        for key, value in cases.items():
            with self.subTest(key=key):
                self.assertIn(self.answer(**{key: value}).code, ('stale', 'invalid'))
        for key in cases:
            with self.subTest(missing=key):
                reply = call(self.host, self.host.answer, {k: v for k, v in self.good.items() if k != key},
                             self.host.tether)
                self.assertEqual(reply.code, 'invalid')
        self.assertEqual(sent(self.host), [])
        self.assertEqual(len(self.host.pending), 1)

    def test_answer_once(self):
        self.assertEqual(self.answer().result, {'answered': True})
        self.assertEqual(sent(self.host), [('respond', '1', {'outcome': {'outcome': 'selected', 'optionId': 'deny'}},
                                            None)])
        self.assertEqual(removed(self.host), [('1', 'answered')])
        self.assertEqual(self.answer(option_id='allow').code, 'stale')
        self.assertEqual(len(sent(self.host)), 1)

    def test_cancel_answers_every_pending_cancelled(self):
        self.host.cancel('test', INTERNAL)
        self.host._pump()
        self.assertEqual(sent(self.host), [
            ('notify', 'session/cancel', {'sessionId': self.host.session_id}),
            ('respond', '1', CANCELLED, None)])
        self.assertEqual(self.answer().code, 'stale')
        self.assertEqual(removed(self.host), [('1', 'cancelled')])

    def test_duplicate_id_denies_both_requests_once(self):
        """r1 finding 10: one id for two open requests. Each request gets exactly one response, and neither is ever
        answered "selected"; the id stays refused until the turn ends."""
        ask(self.host)
        self.assertEqual(sent(self.host), [
            ('respond', '1', CANCELLED, None),
            ('respond', '1', None, {'code': acp_jsonrpc.INVALID_PARAMS, 'message': 'duplicate request id'})])
        self.assertEqual(self.host.pending, {})
        self.assertEqual(self.answer().code, 'stale')
        ask(self.host)  # a third request with the same id in this turn
        self.assertEqual(sent(self.host)[-1][3]['code'], acp_jsonrpc.INVALID_PARAMS)
        self.assertEqual(self.host.pending, {})
        self.assertEqual(len(sent(self.host)), 3)
        self.assertEqual(removed(self.host), [('1', 'duplicate')])
        end_turn(self.host)
        self.assertEqual(self.host.poisoned, set())

    def test_an_unsupported_method_with_a_pending_id_is_a_duplicate(self):
        """r2 finding 10: the duplicate check comes before the method check."""
        agy(self.host, {'jsonrpc': '2.0', 'id': '1', 'method': 'fs/read_text_file', 'params': {'path': '/etc/hostname'}})
        self.assertEqual(sent(self.host), [
            ('respond', '1', CANCELLED, None),
            ('respond', '1', None, {'code': acp_jsonrpc.INVALID_PARAMS, 'message': 'duplicate request id'})])
        self.assertEqual(self.host.pending, {})

    def test_malformed_requests_are_refused(self):
        host = self.host
        bad = copy.deepcopy(PERMISSION['params'])
        del bad['options']
        host.on_agent_request('2', 'session/request_permission', bad)
        other = copy.deepcopy(PERMISSION['params'])
        other['sessionId'] = 'other'
        host.on_agent_request('3', 'session/request_permission', other)
        host.on_agent_request('4', 'fs/read_text_file', {'path': '/etc/passwd'})
        ask(host, '5', toolCallId=['a', 'list'])  # finding 6: no TypeError, a JSON-RPC error
        ask(host, '6', toolCallId={'an': 'object'})
        host.on_agent_request('7', 'session/request_permission', None)
        long = copy.deepcopy(PERMISSION['params'])
        long['options'][0]['name'] = 'x' * (agy_acp_host.MAX_OPTION_TEXT + 1)
        host.on_agent_request('8', 'session/request_permission', long)
        host._pump()
        codes = [(s[1], s[3]['code']) for s in sent(host)]
        self.assertEqual(codes, [('2', -32602), ('3', -32602), ('4', -32601), ('5', -32602), ('6', -32602),
                                 ('7', -32602), ('8', -32602)])
        self.assertEqual(list(host.pending), ['1'])

    def test_too_many_pending_approvals_are_answered_cancelled(self):
        for n in range(2, agy_acp_host.MAX_PENDING + 5):
            ask(self.host, str(n), toolCallId=f'call_{n}')
        self.assertEqual(len(self.host.pending), agy_acp_host.MAX_PENDING)
        self.assertEqual(sent(self.host), [('respond', str(n), CANCELLED, None)
                                           for n in range(agy_acp_host.MAX_PENDING + 1, agy_acp_host.MAX_PENDING + 5)])


class ApprovalLifetimeTest(unittest.TestCase):
    """r1 finding 1: an approval is bound to its turn and retired when its turn, its tool or agy's stream ends."""

    def setUp(self):
        self.host = make_host()
        go(self.host)
        clear(self.host)

    def test_a_request_after_cancel_is_answered_cancelled_at_once(self):
        self.host.cancel('test', INTERNAL)
        clear(self.host)
        ask(self.host, '2')
        self.assertEqual(sent(self.host), [('respond', '2', CANCELLED, None)])
        self.assertEqual(self.host.pending, {})

    def test_a_request_with_no_turn_is_answered_cancelled(self):
        end_turn(self.host)
        clear(self.host)
        ask(self.host, '2')
        self.assertEqual(sent(self.host), [('respond', '2', CANCELLED, None)])
        self.assertEqual(self.host.pending, {})

    def test_the_end_of_its_tool_retires_it(self):
        for status in ('failed', 'completed'):
            with self.subTest(status=status):
                call_id = 'call_' + status
                ask(self.host, status, toolCallId=call_id)
                ask(self.host, 'other-' + status, toolCallId='call_other_' + status)
                clear(self.host)
                update(self.host, sessionUpdate='tool_call_update', toolCallId=call_id, status='in_progress')
                self.assertIn(status, self.host.pending)
                update(self.host, sessionUpdate='tool_call_update', toolCallId=call_id, status=status)
                self.assertEqual(sent(self.host), [('respond', status, CANCELLED, None)])
                self.assertNotIn(status, self.host.pending)
                self.assertIn('other-' + status, self.host.pending)
        self.assertEqual(removed(self.host), [('failed', 'tool_ended'), ('completed', 'tool_ended')])

    def test_a_tool_that_ended_cannot_ask_again(self):
        """r2 finding 3: a terminal status in tool_call or tool_call_update is remembered; a later request for that
        tool is answered "cancelled" and never shown."""
        for kind, status in (('tool_call', 'completed'), ('tool_call', 'failed'), ('tool_call_update', 'completed'),
                             ('tool_call_update', 'failed')):
            with self.subTest(kind=kind, status=status):
                call_id = f'call_{kind}_{status}'
                update(self.host, sessionUpdate=kind, toolCallId=call_id, title='t', status=status)
                clear(self.host)
                ask(self.host, call_id, toolCallId=call_id)
                self.assertEqual(sent(self.host), [('respond', call_id, CANCELLED, None)])
                self.assertNotIn(call_id, self.host.pending)
        self.assertEqual(events(self.host, 'pending_added'), [])

    def test_the_end_of_its_turn_retires_it(self):
        ask(self.host)
        end_turn(self.host)
        self.assertEqual(sent(self.host), [('respond', '1', CANCELLED, None)])
        self.assertEqual(self.host.pending, {})
        self.assertEqual(removed(self.host), [('1', 'turn_ended')])

    def test_an_answer_from_an_old_turn_cannot_approve_a_new_request_with_the_same_ids(self):
        """r2 finding 4: agy may reuse a request id and a tool call id in the next turn. The answer names the approval
        generation (approval_id), so the old answer does not fit the new request."""
        ask(self.host)
        old = binding(self.host)
        end_turn(self.host)
        go(self.host, 'again')
        ask(self.host)
        new = binding(self.host)
        self.assertEqual((new['request_id'], new['tool_call_id']), (old['request_id'], old['tool_call_id']))
        self.assertEqual(call(self.host, self.host.answer, old, self.host.tether).code, 'stale')
        self.assertEqual(selected(self.host), [])

    def test_the_end_of_agys_stream_retires_it_and_refuses_answers(self):
        ask(self.host)
        good = binding(self.host)
        self.host.conn.feed(b'')  # agy closed its stdout
        self.assertEqual(self.host.pending, {})
        self.assertEqual(removed(self.host), [('1', 'agy_stopped')])
        self.assertEqual(call(self.host, self.host.answer, good, self.host.tether).code, 'gone')

    def test_an_answer_that_agy_never_reads_is_not_answered(self):
        """r1 finding 5: an answer counts only once agy's pipe has it."""
        ask(self.host)
        self.host.pipe.broken = True
        self.assertEqual(answer(self.host).code, 'gone')
        self.assertNotIn(('1', 'answered'), removed(self.host))
        self.assertTrue(self.host.conn.closed)

    def test_cancel_queues_session_cancel_once(self):
        ask(self.host)
        self.host.cancel('a', INTERNAL)
        self.host.cancel('b', INTERNAL)
        self.host._pump()
        self.assertEqual([s[0] for s in sent(self.host)], ['notify', 'respond'])


class QueuedAnswerTest(unittest.TestCase):
    """r2 findings 1, 2, 5: a queued answer takes effect only if its authority still holds when agy's pipe has room.

    The pipe has no room (agy does not read), so the answer waits in the queue while the test changes the state.
    """

    def setUp(self):
        self.host = make_host()
        go(self.host)
        ask(self.host)
        clear(self.host)
        self.host.pipe.room = 0
        self.reply = answer(self.host)
        self.assertFalse(self.reply.done)

    def finish(self, code):
        self.host.pipe.room = BIG
        self.host._pump()
        self.assertEqual(self.reply.code, code)
        self.assertEqual(selected(self.host), [])
        self.assertNotIn(('1', 'answered'), removed(self.host))

    def test_nothing_is_published_before_the_write(self):
        self.assertIn('1', self.host.pending)
        self.assertEqual(removed(self.host), [])
        self.assertEqual(answer(self.host).code, 'stale')  # a second answer while the first one waits
        self.host.pipe.room = BIG
        self.host._pump()
        self.assertEqual(self.reply.result, {'answered': True})
        self.assertEqual(removed(self.host), [('1', 'answered')])
        self.assertEqual(len(selected(self.host)), 1)

    def test_cancel_before_the_write(self):
        self.host.cancel('the pane (Ctrl-C)', INTERNAL)
        self.finish('stale')
        self.assertEqual(sent(self.host)[-1], ('respond', '1', CANCELLED, None))

    def test_tool_failure_before_the_write(self):
        update(self.host, sessionUpdate='tool_call_update', toolCallId=CALL_ID, status='failed')
        self.finish('stale')

    def test_tool_call_completed_before_the_write(self):
        update(self.host, sessionUpdate='tool_call', toolCallId=CALL_ID, title='t', status='completed')
        self.finish('stale')

    def test_turn_end_before_the_write(self):
        end_turn(self.host)
        self.finish('stale')

    def test_duplicate_id_before_the_write(self):
        ask(self.host)
        self.finish('stale')

    def test_a_new_request_with_the_same_id_before_the_write(self):
        """The tool ends, its approval retires, and agy asks again with the same id in the same turn: the queued
        answer belongs to the old approval and must not answer the new one. Both lines come in one read, so no
        flush runs between them.
        Rebuild r2 finding 5: the retired approval's "cancelled" answer still waits in the queue, so the id is open
        and the new request is a duplicate: agy could read the old answer as the answer to the new request. It is
        answered with an error and the id is poisoned for the turn."""
        params = copy.deepcopy(PERMISSION['params'])
        params['toolCall']['toolCallId'] = 'call-2'
        agy(self.host,
            {'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': self.host.session_id, 'update': {
                'sessionUpdate': 'tool_call_update', 'toolCallId': CALL_ID, 'status': 'failed'}}},
            {'jsonrpc': '2.0', 'id': '1', 'method': 'session/request_permission', 'params': params})
        self.assertNotIn('1', self.host.pending)
        self.assertIn((str, '1'), self.host.poisoned)
        self.finish('stale')
        self.assertIn(('respond', '1', None, acp_jsonrpc.INVALID_PARAMS), [s[:3] + (s[3] and s[3]['code'],)
                                                                            for s in sent(self.host)])

    def test_stream_loss_before_the_write(self):
        self.host.conn.feed(b'')
        self.finish('gone')

    def test_close_or_signal_before_the_write(self):
        self.host._on_signal(signal.SIGTERM)
        self.finish('closing')

    def test_listener_change_before_the_write(self):
        """r2 finding 5: the peer is checked again at write time. Rebuild r2 #11: a client that fails a check is
        refused for good and dropped, so the real answer comes from a new connection."""
        self.host.gate.refuse = True
        self.finish('refused')
        self.assertIn('1', self.host.pending)  # the approval still waits for a real answer
        self.assertFalse(self.host.pending['1']['answering'])
        self.assertTrue(self.host.tether.refused)
        self.host.gate.refuse = False
        self.assertEqual(answer(self.host, option='deny', client=FakeClient(501)).result, {'answered': True})
        self.assertEqual([s[2]['outcome']['optionId'] for s in selected(self.host)], ['deny'])


class StalledPipeTest(unittest.TestCase):
    """r3 findings 2 and 3: a frame that agy does not read in time ends agy's stream. No state is left in which the
    stream lives but an approval or a cancel is stuck."""

    def test_an_answer_that_agy_does_not_read_ends_the_stream(self):
        host = make_host()
        go(host)
        ask(host)
        host.pipe.room = 0
        reply = answer(host)
        host.mono.now += acp_jsonrpc.WRITE_TIMEOUT - 0.1
        host._pump()
        self.assertFalse(reply.done)
        self.assertTrue(host.pending['1']['answering'])
        host.mono.now += 0.1
        host._pump()
        self.assertEqual(reply.code, 'gone')
        self.assertTrue(host.conn.closed)
        self.assertEqual(removed(host), [('1', 'agy_stopped')])  # retired, never left "being answered"
        self.assertEqual(answer_code_after_stream_end(host), 'gone')

    def test_a_cancel_that_agy_does_not_read_ends_the_stream(self):
        host = make_host()
        go(host)
        clear(host)
        host.pipe.room = 0
        reply = call(host, host.cancel, 'Tether', host.tether, turn_token=token(host))
        self.assertTrue(host.turn['cancelling'])
        host.mono.now += acp_jsonrpc.WRITE_TIMEOUT
        host._pump()
        self.assertEqual(reply.code, 'gone')
        self.assertTrue(host.conn.closed)
        self.assertTrue(host._agy_gone)  # the host stops agy; no live stream keeps a turn marked cancelling
        self.assertIsNone(host.turn)
        self.assertEqual(sent(host), [])

    def test_a_prompt_that_agy_does_not_read_never_starts(self):
        host = make_host()
        host.pipe.room = 0
        reply = go(host)
        host.mono.now += acp_jsonrpc.WRITE_TIMEOUT
        host._pump()
        self.assertEqual(reply.code, 'gone')
        self.assertIsNone(host.turn)
        self.assertEqual(host.state, 'idle')
        self.assertEqual(events(host, 'turn_started'), [])


def answer_code_after_stream_end(host):
    """An answer for the old binding after the stream ended."""
    entry = {'pane': '%7', 'instance': host.instance, 'session': host.session_id, 'request_id': '1',
             'approval_id': '0' * 32, 'tool_call_id': CALL_ID, 'option_id': 'deny'}
    return call(host, host.answer, entry, host.tether).code


class PartialFrameTest(unittest.TestCase):
    """r3 finding 4: success is published only after the last byte; a frame in flight that loses its authority
    closes agy's stream, so agy never reads it whole. Rebuild r2: answers and settings are atomic, so only a prompt
    can still be half written."""

    def test_an_answer_counts_only_after_its_last_byte(self):
        """Rebuild r2 finding 2: an answer is atomic. On a real pipe without room for it, not one byte goes out;
        once agy reads, the whole line goes out in one write and only then does it count. (An answer longer than
        PIPE_BUF cannot be written atomically: its request is answered "cancelled" at receipt, AtomicAuthorityTest.)"""
        host = make_host(pipe=RealPipe(self))
        go(host)
        ask(host)
        host.pipe.read()
        clear(host)
        host.pipe.fill(leave=50)
        reply = answer(host)
        self.assertFalse(host.pipe.tail())
        self.assertFalse(reply.done)
        self.assertNotIn(('1', 'answered'), removed(host))
        self.assertIn('1', host.pending)
        drain(host)
        self.assertEqual(reply.result, {'answered': True})
        self.assertEqual(removed(host), [('1', 'answered')])

    def test_an_answer_in_flight_that_loses_its_approval_closes_the_stream(self):
        """Rebuild r2 finding 2: an answer that waits for room is never half written, so a revocation while it waits
        drops it whole and agy's stream stays open: no partial-authority state exists."""
        codes = {'cancel': 'stale', 'turn end': 'stale', 'tool end': 'stale', 'signal': 'closing',
                 'disconnect': 'refused'}
        for how, code in codes.items():
            with self.subTest(how=how):
                host = make_host(pipe=RealPipe(self))
                go(host)
                ask(host)
                host.pipe.read()
                clear(host)
                host.pipe.fill(leave=50)
                reply = answer(host)
                if how == 'cancel':
                    host.cancel('the pane (Ctrl-C)', INTERNAL)
                elif how == 'turn end':
                    end_turn(host)
                elif how == 'tool end':
                    update(host, sessionUpdate='tool_call_update', toolCallId=CALL_ID, status='completed')
                elif how == 'signal':
                    host._on_signal(signal.SIGTERM)
                else:
                    host.tether.drop()
                drain(host)
                self.assertEqual(reply.code, code)
                self.assertFalse(host.conn.closed)
                self.assertFalse(host.pipe.tail())  # agy reads whole lines only
                self.assertEqual(selected(host), [])
                self.assertNotIn(('1', 'answered'), removed(host))

    def test_a_prompt_counts_only_after_its_last_byte(self):
        host = make_host()
        host.pipe.room = 4096
        reply = go(host, 'p' * 20000)
        self.assertFalse(reply.done)
        self.assertEqual(events(host, 'turn_started'), [])
        self.assertEqual(host.state, 'idle')
        self.assertFalse(host.turn['sent'])
        host.pipe.read(BIG)
        host._pump()
        self.assertEqual(reply.result, {'accepted': True, 'turn': token(host)})
        self.assertEqual(len(events(host, 'turn_started')), 1)
        self.assertEqual(host.state, 'working')

    def test_a_prompt_in_flight_at_shutdown_never_starts_a_turn(self):
        host = make_host()
        host.pipe.room = 4096
        reply = go(host, 'p' * 20000)
        host._on_signal(signal.SIGTERM)
        host._drain_signals()  # the loop step applies signals before it pumps
        host._pump()
        assert_session_ended(self, host, reply)  # rebuild r3: a half-written prompt that loses its authority
        self.assertEqual(events(host, 'turn_started'), [])

    def test_a_setting_in_flight_that_loses_its_authority_closes_the_stream(self):
        """Rebuild r2 finding 2: a setting is atomic. One that waits for room is dropped whole when its authority
        ends; agy's stream stays open and the known settings do not change."""
        for how, code in (('signal', 'closing'), ('disconnect', 'refused')):
            with self.subTest(how=how):
                host = make_host(pipe=RealPipe(self))
                before = copy.deepcopy(host.config_options)
                host.pipe.fill(leave=20)  # the setting frame is longer than this
                reply = call(host, host.set_config, 'mode', 'plan', host.tether)
                self.assertFalse(host.pipe.tail())
                if how == 'signal':
                    host._on_signal(signal.SIGTERM)
                else:
                    host.tether.drop()
                drain(host)
                self.assertEqual(reply.code, code)
                self.assertFalse(host.conn.closed)
                self.assertFalse(host.pipe.tail())
                self.assertEqual(host.config_options, before)

    def test_a_cancel_of_a_prompt_in_flight_ends_the_session(self):
        """Rebuild r2 finding 1 reverses r2's "the prompt is completed, then session/cancel follows": Ctrl-C while the
        prompt is half written ends the agy session. The prompt never counts as accepted; agy gets no whole line."""
        host = make_host()
        host.pipe.room = 4096
        reply = go(host, 'p' * 20000)
        host.cancel('the pane (Ctrl-C)', INTERNAL)
        host.pipe.read(BIG)
        host._pump()
        assert_session_ended(self, host, reply)
        self.assertEqual(sent(host), [])


class EarlyResponseTest(unittest.TestCase):
    """r3 finding 5, made fail-closed in rebuild r3: a response to a request that is not written whole cannot be
    attributed. It never completes the request: it ends the agy session (r2 skipped it)."""

    def test_an_early_config_answer_ends_the_session(self):
        host = make_host()
        before = copy.deepcopy(host.config_options)
        host.pipe.room = 0
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        options = config_with('mode', currentValue='plan')
        agy(host, {'jsonrpc': '2.0', 'id': host.conn._queue[-1].rid, 'result': {'configOptions': options}})
        assert_session_ended(self, host, reply)
        self.assertEqual(sent(host), [])
        self.assertEqual(host.config_options, before)

    def test_an_early_prompt_answer_ends_the_session(self):
        host = make_host()
        host.pipe.room = 0
        reply = go(host)
        agy(host, {'jsonrpc': '2.0', 'id': host.conn._queue[-1].rid, 'result': END_TURN})
        assert_session_ended(self, host, reply)
        self.assertEqual(events(host, 'turn_ended'), [])
        self.assertEqual(events(host, 'turn_started'), [])


class TerminalToolTest(unittest.TestCase):
    """r3 finding 6: a tool that ended can never be approved in its turn."""

    def setUp(self):
        self.host = make_host()
        go(self.host)
        clear(self.host)

    def test_a_request_that_says_its_tool_ended_is_cancelled(self):
        for status in ('completed', 'failed'):
            with self.subTest(status=status):
                ask(self.host, status, status=status)
                self.assertEqual(sent(self.host)[-1], ('respond', status, CANCELLED, None))
                self.assertNotIn(status, self.host.pending)
        self.assertEqual(events(self.host, 'pending_added'), [])

    def test_a_finished_tool_is_never_forgotten_in_its_turn(self):
        for status in ('completed', 'failed'):
            with self.subTest(status=status):
                host = make_host()
                go(host)
                update(host, sessionUpdate='tool_call_update', toolCallId='first', status=status)
                for n in range(1001):  # past the old cap of 1,000 that evicted the first one
                    update(host, sessionUpdate='tool_call', toolCallId=f'later_{n}', title='t', status=status)
                clear(host)
                ask(host, '9', toolCallId='first')
                self.assertEqual(sent(host), [('respond', '9', CANCELLED, None)])
                self.assertEqual(host.pending, {})

    def test_past_the_cap_every_approval_of_the_turn_is_refused(self):
        host = self.host
        with unittest.mock.patch.object(agy_acp_host, 'MAX_ENDED_TOOLS', 3):
            for n in range(4):
                update(host, sessionUpdate='tool_call_update', toolCallId=f'c{n}', status='completed')
            self.assertTrue(host.ended_overflow)
            self.assertEqual(len(host.ended_tools), 3)
            clear(host)
            ask(host, '9', toolCallId='never_seen')
            self.assertEqual(sent(host), [('respond', '9', CANCELLED, None)])
            end_turn(host)
            go(host, 'next')  # the next turn starts with a clean list
            self.assertFalse(host.ended_overflow)
            ask(host, '10', toolCallId='c0')
            self.assertIn('10', host.pending)


class StaleCancelTest(unittest.TestCase):
    def test_a_cancel_for_an_ended_turn_is_not_written(self):
        host = make_host()
        go(host)
        clear(host)
        host.pipe.room = 0
        host.cancel('the pane (Ctrl-C)', INTERNAL)
        end_turn(host)
        host.pipe.room = BIG
        host._pump()
        self.assertEqual(sent(host), [])
        self.assertIsNone(host.turn)

    def test_a_tether_cancel_names_the_turn_it_saw(self):
        """r3 finding 9: Stop targets the displayed turn. A cancel for a turn that ended never stops the next one."""
        host = make_host()
        go(host)
        old = token(host)
        end_turn(host)
        go(host, 'next')
        clear(host)
        reply = call(host, host.cancel, 'Tether', host.tether, turn_token=old)
        self.assertEqual(reply.code, 'stale')
        self.assertFalse(host.turn['cancelling'])
        self.assertEqual(sent(host), [])
        self.assertEqual(call(host, host.cancel, 'Tether', host.tether).code, 'invalid')  # no turn named
        reply = call(host, host.cancel, 'Tether', host.tether, turn_token=token(host))
        self.assertEqual(reply.result, {'cancelled_turn': True, 'cancelled_requests': 0})
        self.assertEqual([s[:2] for s in sent(host)], [('notify', 'session/cancel')])

    def test_dispatch_passes_the_turn(self):
        host = make_host()
        go(host)
        clear(host)
        reply = call(host, host.dispatch, host.tether,
                     {'op': 'cancel', 'id': 1, 'session': host.session_id, 'turn': 'f' * 32})
        self.assertEqual(reply.code, 'stale')
        reply = call(host, host.dispatch, host.tether,
                     {'op': 'cancel', 'id': 2, 'session': host.session_id, 'turn': token(host)})
        self.assertEqual(reply.result['cancelled_turn'], True)


class QueuedPromptTest(unittest.TestCase):
    """The turn starts, and Tether hears "accepted", only once agy's pipe has the prompt."""

    def setUp(self):
        self.host = make_host()
        self.host.pipe.room = 0
        self.reply = go(self.host)

    def started(self):
        return events(self.host, 'turn_started')

    def flush(self):
        self.host.pipe.room = BIG
        self.host._pump()

    def test_accepted_after_the_write(self):
        self.assertEqual(self.host.state, 'idle')
        self.assertFalse(self.host.turn['sent'])
        self.assertEqual(self.started(), [])
        self.flush()
        self.assertEqual(self.reply.result, {'accepted': True, 'turn': token(self.host)})
        self.assertEqual(self.host.state, 'working')
        self.assertEqual(len(self.started()), 1)

    def test_cancel_before_the_write_drops_the_prompt(self):
        self.host.cancel('the pane (Ctrl-C)', INTERNAL)
        self.flush()
        self.assertEqual(self.reply.code, 'stale')
        self.assertEqual(sent(self.host), [])  # no prompt, and no session/cancel for a turn agy never had
        self.assertIsNone(self.host.turn)
        self.assertEqual(self.host.state, 'idle')
        self.assertEqual(self.started(), [])

    def test_listener_change_before_the_write_drops_the_prompt(self):
        self.host.gate.refuse = True
        self.flush()
        self.assertEqual(self.reply.code, 'refused')
        self.assertEqual(sent(self.host), [])
        self.assertIsNone(self.host.turn)
        self.assertEqual(self.started(), [])

    def test_signal_before_the_write_drops_the_prompt(self):
        self.host._on_signal(signal.SIGTERM)
        self.flush()
        self.assertEqual(self.reply.code, 'closing')
        self.assertEqual(sent(self.host), [])
        self.assertEqual(self.started(), [])


class DuringVerifyTest(unittest.TestCase):
    """r3 finding 1: the peer check takes time. A signal, a hangup or a close that comes during it is seen after it,
    at the same commit point, before any byte goes out."""

    EVENTS = {
        'signal': (lambda host: host._on_signal(signal.SIGTERM), 'closing'),
        'hangup': (lambda host: setattr(host.tether, 'hung', True), 'refused'),
        'close': (lambda host: host.dispatch(FakeClient(501), {'op': 'close', 'session': host.session_id}, Reply()),
                  'closing'),
    }

    def run_op(self, op, event):
        host = make_host()
        if op != 'prompt':
            go(host)
        if op == 'answer':
            ask(host)
        clear(host)
        before = copy.deepcopy(host.config_options)
        effect, code = self.EVENTS[event]
        host.gate.during = lambda: effect(host)
        if op == 'answer':
            reply = answer(host)
        elif op == 'prompt':
            reply = go(host)
        elif op == 'set_config':
            reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        else:
            reply = call(host, host.cancel, 'Tether', host.tether, turn_token=token(host))
        agy_answers(host)
        self.assertEqual(reply.code, code)
        self.assertEqual(host.config_options, before)
        if event == 'close':
            self.assertEqual(selected(host), [])
            self.assertFalse(any(s[1] in ('session/set_config_option', 'session/prompt') for s in sent(host)))
            self.assertEqual(host.pending, {})
            if op == 'prompt':
                self.assertIsNone(host.turn)
                self.assertEqual(events(host, 'turn_started'), [])
            else:
                self.assertTrue(host.turn['cancelling'])
        else:
            self.assertEqual(sent(host), [])
            self.assertEqual(removed(host), [])
            if op == 'prompt':
                self.assertIsNone(host.turn)
                self.assertEqual(events(host, 'turn_started'), [])
            else:
                self.assertFalse(host.turn['cancelling'])
            if op == 'answer':
                self.assertFalse(host.pending['1']['answering'])

    def test_each_op_and_event(self):
        for op in ('answer', 'prompt', 'set_config', 'cancel'):
            for event in self.EVENTS:
                with self.subTest(op=op, event=event):
                    self.run_op(op, event)

    def test_hello_snapshot_and_close_check_the_peer(self):
        for op in ('hello', 'snapshot', 'close'):
            with self.subTest(op=op):
                host = make_host()
                host.gate.refuse = True
                reply = call(host, host.dispatch, host.tether, {'op': op, 'id': 1, 'session': host.session_id})
                self.assertEqual(reply.code, 'refused')
                self.assertFalse(host.tether.subscribed)
                self.assertIsNone(host._shutdown)

    def test_a_signal_during_the_close_check(self):
        host = make_host()
        host.gate.during = lambda: host._on_signal(signal.SIGHUP)
        reply = call(host, host.dispatch, host.tether, {'op': 'close', 'id': 1, 'session': host.session_id})
        self.assertEqual(reply.code, 'closing')
        self.assertEqual(host._shutdown, 'pane closed')


class ResultShapeTest(unittest.TestCase):
    """r2 finding 7, r3 finding 7: a result without the fields its method needs changes no state."""

    def test_a_prompt_result_without_a_stop_reason_is_an_error(self):
        for result in (None, {}, [], {'stopReason': ''}, {'stopReason': 5}, 'end_turn'):
            with self.subTest(result=result):
                host = make_host()
                go(host)
                end_turn(host, result)
                [ended] = events(host, 'turn_ended')
                self.assertIsNone(ended['stop_reason'])
                self.assertIn('without a stopReason', ended['error'])
                self.assertEqual(host.state, 'idle')

    def set_mode(self, host, result):
        host.replies['session/set_config_option'] = {'result': result}
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        agy_answers(host)
        return reply

    def test_an_incomplete_config_answer_changes_nothing(self):
        full = {'configOptions': config_with('mode', currentValue='plan')}
        without_target = {'configOptions': [o for o in full['configOptions'] if o['id'] != 'mode']}
        no_value = copy.deepcopy(full)
        for option in no_value['configOptions']:
            option.pop('currentValue', None)
        # r3 finding 7: the three known ids and the asked value, without the choices
        bare = {'configOptions': [{'id': o['id'], 'currentValue': o['currentValue']} for o in full['configOptions']]}
        no_choices = copy.deepcopy(full)
        for option in no_choices['configOptions']:
            if option['id'] == 'mode':
                option['options'] = []
        value_not_offered = {'configOptions': config_with('mode', currentValue='plan', options=[
            {'value': 'default', 'name': 'Default'}])}
        without_known = {'configOptions': [o for o in full['configOptions'] if o['id'] != 'model']}
        for name, result in (('null', []), ('empty', {'_': 1}), ('no list', {'configOptions': {}}),
                             ('empty list', {'configOptions': []}), ('no target', without_target),
                             ('no current value', no_value), ('not objects', {'configOptions': ['mode']}),
                             ('bare', bare), ('no choices', no_choices), ('value not offered', value_not_offered),
                             ('a known option missing', without_known)):
            with self.subTest(name=name):
                host = make_host()
                before = copy.deepcopy(host.config_options)
                self.assertEqual(self.set_mode(host, result).code, 'agent_error')
                self.assertEqual(host.config_options, before)
                self.assertEqual(events(host, 'config'), [])
                # the choices are still known: the next setting works
                self.assertEqual(self.set_mode(host, full).result['config_options'], full['configOptions'])
        host = make_host()
        self.set_mode(host, full)
        self.assertEqual(agy_acp_host._current_value(host.config_options, 'mode'), 'plan')

    def test_an_incomplete_notification_changes_nothing(self):
        host = make_host()
        before = copy.deepcopy(host.config_options)
        update(host, sessionUpdate='config_option_update',
               configOptions=[{'id': 'mode', 'currentValue': 'plan'}])
        self.assertEqual(host.config_options, before)

    def test_a_withdrawn_choice_drops_the_queued_setting(self):
        host = make_host()
        host.pipe.room = 0
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        update(host, sessionUpdate='config_option_update', configOptions=config_with('mode', options=[
            {'value': 'default', 'name': 'Default'}, {'value': 'auto', 'name': 'Auto'}]))
        host.pipe.room = BIG
        host._pump()
        self.assertEqual(reply.code, 'stale')
        self.assertEqual(sent(host), [])

    def test_a_config_answer_that_agy_never_sends_times_out(self):
        host = make_host()
        host.hold_config = True
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        self.assertEqual(len(sent(host)), 1)
        host.mono.now += agy_acp_host.CONFIG_TIMEOUT
        host._pump()
        self.assertEqual(reply.code, 'expired')  # rebuild r2 finding 9
        self.assertEqual(len(reply.calls), 1)


class ConfigOrderTest(unittest.TestCase):
    """r2 finding 6: set_config is checked at write time and its answer is applied in wire order."""

    def test_a_newer_notification_wins_over_the_answer(self):
        host = make_host()
        host.hold_config = True
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        rid = last_id(host, 'session/set_config_option')
        answered = config_with('mode', currentValue='plan')
        newer = config_with('mode', currentValue='default')
        agy(host, {'jsonrpc': '2.0', 'id': rid, 'result': {'configOptions': answered}},  # in one read
            {'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': host.session_id, 'update': {
                'sessionUpdate': 'config_option_update', 'configOptions': newer}}})
        self.assertEqual(reply.result['config_options'], answered)
        self.assertEqual(agy_acp_host._current_value(host.config_options, 'mode'), 'default')

    def test_shutdown_before_the_write_drops_set_config(self):
        host = make_host()
        host.pipe.room = 0
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        host._on_signal(signal.SIGTERM)
        host.pipe.room = BIG
        host._pump()
        self.assertEqual(reply.code, 'closing')
        self.assertEqual(sent(host), [])
        self.assertNotEqual(agy_acp_host._current_value(host.config_options, 'mode'), 'plan')

    def test_a_signal_during_the_start_drops_session_new(self):
        host = make_host()
        host.session_id = None
        host._on_signal(signal.SIGTERM)
        with self.assertRaises(agy_acp_host.StartError) as caught:
            host._open_session()
        self.assertIn('stopped before the start ended', str(caught.exception))
        self.assertEqual(sent(host), [])


class StreamLossTest(unittest.TestCase):
    """r2 finding 1: an approval is never written after agy's stream is lost."""

    def test_no_byte_after_stream_loss(self):
        host = make_host()
        go(host)
        ask(host)
        clear(host)
        host.pipe.room = 0
        reply = answer(host)
        host.conn.abort('agy stopped reading')
        host.pipe.room = BIG
        host._pump()
        self.assertEqual(reply.code, 'gone')
        self.assertEqual(len(host.pipe.data), host.mark)


class WireOrderTest(unittest.TestCase):
    """r1 finding 2: the host's state and agy's wire change in one order, so Ctrl-C right after a prompt cancels it."""

    def test_cancel_right_after_prompt_reaches_agy_after_the_prompt(self):
        host = make_host()
        for _ in range(3):
            clear(host)
            go(host, 'x')
            host.cancel('the pane (Ctrl-C)', INTERNAL)
            host._pump()
            self.assertEqual([s[1] for s in sent(host)], ['session/prompt', 'session/cancel'])
            end_turn(host, {'stopReason': 'cancelled'})
            self.assertIsNone(host.turn)


class ClosingTest(unittest.TestCase):
    """r1 finding 5: once a close, a signal or the end of agy's stream starts, every write from Tether is refused."""

    def test_close_refuses_later_writes(self):
        host = make_host()
        session = host.session_id
        self.assertEqual(call(host, host.dispatch, host.tether, {'op': 'close', 'session': session}).result,
                         {'closing': True})
        for op, run in (('prompt', lambda: go(host, 'hi')),
                        ('set_config', lambda: call(host, host.set_config, 'mode', 'plan', host.tether)),
                        ('cancel', lambda: call(host, host.cancel, 'Tether', host.tether, turn_token='t')),
                        ('close', lambda: call(host, host.dispatch, host.tether, {'op': 'close', 'session': session}))):
            with self.subTest(op=op):
                self.assertEqual(run().code, 'closing')
        self.assertEqual(sent(host), [])
        self.assertEqual(host.cancel('shutdown', INTERNAL), {'cancelled_turn': False, 'cancelled_requests': 0})

    def test_a_signal_or_eof_refuses_a_tether_cancel(self):
        """r2 finding 11: an external cancel is refused once a close, a signal or EOF starts."""
        for how, code in (('signal', 'closing'), ('eof', 'gone')):
            with self.subTest(how=how):
                host = make_host()
                go(host)
                turn = host.turn
                if how == 'signal':
                    host._on_signal(signal.SIGTERM)
                    host._drain_signals()
                else:
                    host.conn.feed(b'')
                self.assertEqual(call(host, host.cancel, 'Tether', host.tether, turn_token=turn['token']).code, code)
                self.assertFalse(turn['cancelling'])

    def test_an_answer_after_close_or_a_signal_is_refused(self):
        for how in ('close', 'signal'):
            with self.subTest(how=how):
                host = make_host()
                go(host)
                ask(host)
                good = binding(host)
                if how == 'close':
                    call(host, host.dispatch, host.tether, {'op': 'close', 'session': host.session_id})
                else:
                    host._on_signal(signal.SIGTERM)
                    host._drain_signals()
                self.assertEqual(call(host, host.answer, good, host.tether).code, 'closing')
                self.assertEqual(selected(host), [])

    def test_a_lost_stream_refuses_writes(self):
        host = make_host()
        host.conn.feed(b'')
        self.assertEqual(go(host, 'hi').code, 'gone')
        self.assertEqual(host.state, 'idle')
        self.assertIsNone(host.turn)


class CancelPeerTest(unittest.TestCase):
    """r2 finding 5 for cancel: the peer check and the cancel are one loop step.

    The session/cancel frame itself is INTERNAL: the cancel already took effect in the host (the turn is cancelling
    and its approvals are retired), so agy must hear it even if the listener changes after that."""

    def test_a_listener_change_cancels_nothing(self):
        host = make_host()
        go(host)
        clear(host)
        host.gate.refuse = True
        reply = call(host, host.dispatch, host.tether,
                     {'op': 'cancel', 'id': 1, 'session': host.session_id, 'turn': token(host)})
        self.assertEqual(reply.code, 'refused')
        self.assertFalse(host.turn['cancelling'])
        self.assertEqual(sent(host), [])

    def test_a_listener_change_after_the_cancel_still_tells_agy(self):
        host = make_host()
        go(host)
        clear(host)
        host.pipe.room = 0
        reply = call(host, host.dispatch, host.tether,
                     {'op': 'cancel', 'id': 1, 'session': host.session_id, 'turn': token(host)})
        host.gate.refuse = True
        host.pipe.room = BIG
        host._pump()
        self.assertEqual(reply.result, {'cancelled_turn': True, 'cancelled_requests': 0})
        self.assertEqual([frame[:2] for frame in sent(host)], [('notify', 'session/cancel')])


class SessionCheckTest(unittest.TestCase):
    """Finding 7: refuse a resumed session id or a mode that differs from the one asked for."""

    def host(self, resume, result):
        host = make_host(resume=resume)
        host.capabilities = {'sessionCapabilities': {'resume': {}}, 'loadSession': True}
        host.replies['session/resume'] = {'result': result}
        return host

    def test_resume_must_return_the_same_session(self):
        with self.assertRaises(agy_acp_host.StartError) as caught:
            self.host('wanted', {'sessionId': 'another'})._open_session()
        self.assertIn("'another'", str(caught.exception))
        host = self.host('wanted', {'sessionId': 'wanted'})
        host._open_session()
        self.assertEqual(host.session_id, 'wanted')
        with self.assertRaises(agy_acp_host.StartError):  # agy 1.5.30 resume returns the id: none is no proof
            self.host('wanted', {})._open_session()
        with self.assertRaises(agy_acp_host.StartError):
            self.host('wanted', {'sessionId': None})._open_session()

    def load_host(self, result):
        host = make_host(resume='wanted')
        host.capabilities = {'sessionCapabilities': {}, 'loadSession': True}
        host.replies['session/load'] = {'result': result}
        return host

    def test_load_must_not_open_another_session(self):
        with self.assertRaises(agy_acp_host.StartError) as caught:
            self.load_host({'sessionId': 'another'})._open_session()
        self.assertIn("'another'", str(caught.exception))
        host = self.load_host({'sessionId': 'wanted'})
        host._open_session()
        self.assertEqual(host.session_id, 'wanted')
        self.assertEqual(sent(host)[-1][1], 'session/load')
        # r2 finding 7: agy 1.5.30 names the session in its load result (probe p1b); a result that does not is no
        # proof that the asked session is open
        for result in ({}, [], {'sessionId': None}):
            with self.subTest(result=result), self.assertRaises(agy_acp_host.StartError):
                self.load_host(result)._open_session()

    def test_a_result_that_is_not_an_object_stops_the_start(self):
        for method, resume in (('session/new', None), ('session/resume', 'wanted')):
            for result in ([], 'x', 5):
                with self.subTest(method=method, result=result):
                    host = self.host(resume, result) if resume else make_host()
                    host.replies[method] = {'result': result}
                    with self.assertRaises(agy_acp_host.StartError) as caught:
                        host._open_session()
                    self.assertIn('not an object', str(caught.exception))

    def test_new_session_needs_an_id(self):
        host = make_host()
        host.replies['session/new'] = {'result': {'configOptions': []}}
        with self.assertRaises(agy_acp_host.StartError):
            host._open_session()

    def test_a_silent_agy_stops_the_start_on_the_clock(self):
        host = make_host()
        host.session_id = None

        def step(timeout):  # agy reads the request and never answers
            host._pump()
            host.mono.now += max(timeout, 0.01)
        host._step = step
        with self.assertRaises(agy_acp_host.StartError) as caught:
            host._open_session()
        self.assertIn('no answer in', str(caught.exception))

    def test_a_refused_or_ignored_mode_stops_the_start(self):
        host = make_host()
        host.replies['session/set_config_option'] = {'error': {'code': -32602, 'message': 'no'}}
        with self.assertRaises(agy_acp_host.StartError):
            host._apply_config({'mode': 'plan'})
        host = make_host()
        host.keep = {'mode'}
        with self.assertRaises(agy_acp_host.StartError) as caught:
            host._apply_config({'mode': 'plan'})
        self.assertIn('kept mode', str(caught.exception))

    def test_a_refused_model_only_warns(self):
        host = make_host()
        host.keep = {'model'}
        host._apply_config({'model': 'gemini-4-carbon', 'mode': 'plan'})
        self.assertEqual([w['config_id'] for w in events(host, 'warning')], ['model'])
        self.assertEqual(host.desired['mode'], 'plan')


class SignalTest(unittest.TestCase):
    """Handlers only record a signal; the loop applies it."""

    def test_signals_are_applied_by_the_loop(self):
        host = make_host()
        go(host)
        host._on_signal(signal.SIGINT)
        self.assertFalse(host._sig_cancel)  # nothing happens inside the handler
        host._drain_signals()
        self.assertTrue(host._sig_cancel)
        host._on_signal(signal.SIGHUP)
        host._on_signal(signal.SIGTERM)
        host._drain_signals()
        self.assertEqual(host._shutdown, 'pane closed')  # the first reason stays



def queue_host(test, folder=None):
    host = make_host()
    if folder is None:
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        folder = tmp.name
    host.runtime_dir = Path(folder)
    return host


def later(host, text):
    """A message sent with the queue flag."""
    return call(host, host.prompt, {'session': host.session_id, 'text': text, 'queue': True}, host.tether)


def take(host, client=None, **request):
    result = Reply()
    try:
        result(host.unqueue({'session': host.session_id, **request}, client or host.tether))
    except OpError as exc:
        result(error=exc)
    return result


def prompts(host):
    return [f['params']['prompt'][0]['text'] for f in frames(host) if f.get('method') == 'session/prompt']


def waiting(host):
    return [(e['text'], e['held']) for e in host.snapshot()['queue']]


class QueueTest(unittest.TestCase):
    """B1930: a message sent while the agent works waits in the host and goes out once, in order."""

    def test_messages_go_out_once_in_order(self):
        host = queue_host(self)
        go(host, 'first')
        texts = [f'message {n}' for n in range(5)]
        for text in texts:
            self.assertTrue(later(host, text).result['queued'])
        self.assertEqual(prompts(host), ['first'])
        for n in range(5):
            self.assertEqual(waiting(host), [(t, False) for t in texts[n:]])
            end_turn(host)
            self.assertEqual(prompts(host), ['first'] + texts[:n + 1])
            self.assertEqual(host.state, 'working')
        end_turn(host)
        self.assertEqual((host.state, host.queue), ('idle', []))
        self.assertEqual(prompts(host), ['first'] + texts)
        self.assertEqual(list(host.runtime_dir.iterdir()), [])

    def test_an_idle_host_sends_at_once(self):
        host = queue_host(self)
        self.assertTrue(later(host, 'hi').result['accepted'])
        self.assertEqual((prompts(host), host.queue), (['hi'], []))

    def test_cancel_takes_one_message(self):
        host = queue_host(self)
        go(host, 'first')
        one, two = later(host, 'one').result['id'], later(host, 'two').result['id']
        self.assertEqual(take(host, message=one).result['text'], 'one')
        self.assertEqual(take(host, message=one).code, 'stale')
        end_turn(host)
        self.assertEqual(prompts(host), ['first', 'two'])
        self.assertEqual(take(host, message=two).code, 'stale')
        # B1942: the snapshot and each queue event name what was taken back, never what was sent
        self.assertEqual(host.snapshot()['taken'], [one])
        self.assertEqual(events(host, 'queue')[-1]['taken'], [one])

    def test_taken_back_ids_keep_the_last_ones(self):
        host = queue_host(self)
        go(host, 'first')
        ids = []
        for n in range(agy_acp_host.TAKEN_IDS + 2):
            ids.append(later(host, f'm{n}').result['id'])
            take(host, message=ids[-1])
        later(host, 'held one')
        call(host, host.cancel, 'Tether', host.tether, turn_token=token(host))
        end_turn(host, {'stopReason': 'cancelled'})
        held = host.queue[0]['id']
        take(host, held=True)
        self.assertEqual(host.snapshot()['taken'], ids[3:] + [held])

    def test_a_message_that_goes_out_now_cannot_be_cancelled(self):
        host = queue_host(self)
        go(host, 'first')
        one = later(host, 'one').result['id']
        host.pipe.room = 0
        end_turn(host)
        self.assertEqual(take(host, message=one).code, 'busy')
        host.pipe.room = BIG
        host._pump()
        self.assertEqual((prompts(host), host.queue), (['first', 'one'], []))

    def test_stop_holds_what_waits(self):
        host = queue_host(self)
        go(host, 'first')
        later(host, 'one')
        later(host, 'two')
        call(host, host.cancel, 'Tether', host.tether, turn_token=token(host))
        later(host, 'after the stop')
        end_turn(host, {'stopReason': 'cancelled'})
        self.assertEqual(prompts(host), ['first', 'after the stop'])
        self.assertEqual(waiting(host), [('one', True), ('two', True)])
        self.assertEqual(take(host, held=True).result, {'text': 'one\n\ntwo', 'unsure': False})
        self.assertEqual(take(host, held=True).result['text'], '')

    def test_ctrl_c_in_the_pane_holds_what_waits(self):
        host = queue_host(self)
        go(host, 'first')
        later(host, 'one')
        host.cancel('Ctrl-C', agy_acp_host.INTERNAL)
        end_turn(host, {'stopReason': 'cancelled'})
        self.assertEqual((prompts(host), waiting(host)), (['first'], [('one', True)]))

    def test_a_message_waits_for_a_turn_that_the_agent_started(self):
        host = queue_host(self)
        host._auto = 'auto'
        host._open_auto_turn()
        later(host, 'one')
        host._pump()
        self.assertEqual(prompts(host), [])
        host._auto = None
        host._end_auto_turn(None)
        host._pump()
        self.assertEqual(prompts(host), ['one'])

    def test_an_agent_turn_that_starts_first_keeps_the_message(self):
        host = queue_host(self)
        go(host, 'first')
        later(host, 'one')
        host.pipe.room = 0
        end_turn(host)
        host._auto = 'auto'  # the agent starts a turn before the first byte goes out
        host.pipe.room = BIG
        host._pump()
        self.assertEqual((prompts(host), waiting(host)), (['first'], [('one', False)]))
        host._auto = None
        host._end_auto_turn(None)
        host._pump()
        self.assertEqual(prompts(host), ['first', 'one'])

    def test_a_queued_message_does_not_answer_an_approval(self):
        host = queue_host(self)
        go(host, 'first')
        ask(host)
        later(host, 'yes')
        self.assertEqual((prompts(host), len(host.pending)), (['first'], 1))

    def test_other_sessions_and_refused_callers_queue_nothing(self):
        host = queue_host(self)
        go(host, 'first')
        one = later(host, 'one').result['id']
        self.assertEqual(call(host, host.prompt, {'session': 'other', 'text': 'x', 'queue': True}, host.tether).code, 'stale')
        self.assertEqual(take(host, session='other', message=one).code, 'stale')
        host.gate.refuse = 'not Tether'
        self.assertEqual(later(host, 'two').code, 'refused')
        self.assertEqual(waiting(host), [('one', False)])

    def test_the_queue_has_a_limit(self):
        host = queue_host(self)
        go(host, 'first')
        for n in range(agy_acp_host.MAX_QUEUE):
            later(host, str(n))
        self.assertEqual(later(host, 'more').code, 'full')
        host.queue = []
        later(host, 'x' * 90_000), later(host, 'x' * 90_000)
        self.assertEqual(later(host, 'x' * 90_000).code, 'full')

    def test_a_message_that_cannot_be_saved_is_not_taken(self):
        host = make_host()  # its runtime folder does not exist
        go(host, 'first')
        self.assertEqual((later(host, 'one').code, host.queue), ('failed', []))

    def test_a_message_is_held_when_its_send_cannot_be_recorded(self):
        host = queue_host(self)
        go(host, 'first')
        later(host, 'one')
        later(host, 'two')
        with unittest.mock.patch.object(host, '_write_file', side_effect=OSError('disk full')):
            end_turn(host)
        host._pump()
        self.assertEqual((prompts(host), host.state), (['first'], 'idle'))
        self.assertEqual([(e['text'], e['held'], e['sending']) for e in host.queue],
                         [('one', True, False), ('two', True, False)])
        self.assertEqual(take(host, held=True).result['text'], 'one\n\ntwo')

    def test_an_idle_close_waits_for_the_queue(self):
        host = queue_host(self)
        go(host, 'first')
        later(host, 'one')
        host.cancel('Ctrl-C', agy_acp_host.INTERNAL)
        end_turn(host, {'stopReason': 'cancelled'})
        with self.assertRaises(OpError) as caught:
            host.dispatch(host.tether, {'op': 'close', 'session': host.session_id, 'only_idle': True}, None)
        self.assertIn('queued message', caught.exception.message)

    def test_a_new_host_of_the_session_takes_over_what_was_not_sent(self):
        old = queue_host(self)
        go(old, 'first')
        later(old, 'one')
        later(old, 'two')
        old.queue[0]['sending'] = True  # it died while it wrote this one
        old._save_queue()
        path = old._queue_path()
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        same = queue_host(self, old.runtime_dir)
        same._load_queue()
        self.assertEqual(same.queue, [], 'the old host still runs')
        data = json.loads(path.read_text())
        path.write_text(json.dumps({**data, 'start': '1'}))
        other = queue_host(self, old.runtime_dir)
        other.session_id = 'other'
        other._load_queue()
        self.assertEqual(other.queue, [], 'another conversation')
        same._load_queue()
        self.assertEqual([(e['text'], e['held'], e['unsure']) for e in same.queue], [('one', True, True), ('two', True, False)])
        self.assertEqual(list(old.runtime_dir.iterdir()), [same._queue_path()])
        same._pump()
        self.assertEqual(prompts(same), [])
        self.assertTrue(take(same, held=True).result['unsure'])


class HostStateTest(unittest.TestCase):
    def test_prompt_refuses_while_busy_and_frees_on_end(self):
        host = make_host()
        session = host.session_id
        go(host, 'hi')
        self.assertEqual(host.state, 'working')
        self.assertEqual(go(host, 'again').code, 'busy')
        end_turn(host)
        self.assertEqual(host.state, 'idle')
        self.assertEqual(call(host, host.prompt, {'session': 'other', 'text': 'hi'}, host.tether).code, 'stale')
        self.assertEqual(call(host, host.prompt, {'session': session, 'text': '  '}, host.tether).code, 'invalid')

    def test_set_config_checks_offered_values(self):
        host = make_host()
        self.assertEqual(call(host, host.set_config, 'model', 'gemini-9', host.tether).code, 'invalid')
        self.assertEqual(call(host, host.set_config, 'sandbox', 'off', host.tether).code, 'invalid')
        self.assertEqual(sent(host), [])
        host._apply_config({'mode': 'plan', 'thought_level': 'low', 'model': 'gemini-4-carbon'})
        self.assertEqual([s[2]['configId'] for s in sent(host) if s[0] == 'request'],
                         ['model', 'thought_level', 'mode'])
        self.assertEqual(host.desired, {'model': 'gemini-4-carbon', 'thought_level': 'low', 'mode': 'plan'})

    def test_updates_for_other_sessions_and_replays_are_dropped(self):
        host = make_host()
        host.on_agent_notification('session/update', {'sessionId': 'other', 'update': {'sessionUpdate': 'x'}})
        host._replaying = True
        host.on_agent_notification('session/update', {'sessionId': host.session_id, 'update': {'sessionUpdate': 'x'}})
        host._replaying = False
        options = config_with('model', currentValue='gemini-4-carbon')
        update(host, sessionUpdate='config_option_update', configOptions=options)
        self.assertEqual([e['event']['update']['sessionUpdate'] for e in host.event_list()], ['config_option_update'])
        self.assertEqual(host.config_options[0]['currentValue'], 'gemini-4-carbon')

    def test_large_updates_are_slimmed_and_the_buffer_is_bounded(self):
        """Finding 6: a 2 MiB update is not kept whole, and the event buffer stays under its byte limit."""
        host = make_host()
        big = {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'y' * (2 << 20)}}
        host.on_agent_notification('session/update', {'sessionId': host.session_id, 'update': big})
        kept = host.event_list()[-1]['event']['update']
        self.assertEqual(kept, {'truncated': True, 'sessionUpdate': 'agent_message_chunk'})
        for _ in range(60):
            host.emit({'type': 'x', 'blob': 'z' * (200 << 10)})
        self.assertLessEqual(host.event_bytes, agy_acp_host.EVENT_BYTES)
        self.assertEqual(host.event_bytes, sum(size for _item, size in host.events))

    def test_many_short_fields_are_counted(self):
        """r2 finding 8: the cap counts the slimmed update; 9000 short strings no longer pass whole."""
        host = make_host()
        wide = {'sessionUpdate': 'agent_message_chunk', **{f'k{n}': 'v' * 1000 for n in range(9000)}}
        host.on_agent_notification('session/update', {'sessionId': host.session_id, 'update': wide})
        item = host.event_list()[-1]
        self.assertTrue(item['event']['update']['truncated'])
        self.assertLessEqual(len(json.dumps(item['event']['update'])), agy_acp_host.MAX_UPDATE_BYTES)
        self.assertLessEqual(host.event_bytes, agy_acp_host.MAX_UPDATE_BYTES + 200)

    def test_one_oversized_event_is_not_kept(self):
        """r2 finding 8: an event over the byte cap is replaced, and eviction also removes the last big event."""
        host = make_host()
        host.emit({'type': 'huge', 'blob': 'z' * (agy_acp_host.MAX_EVENT_BYTES + 10)})
        [item] = host.event_list()
        self.assertEqual(item['event']['type'], 'huge')
        self.assertTrue(item['event']['truncated'])
        self.assertNotIn('blob', item['event'])
        self.assertLess(host.event_bytes, 200)
        host.events.clear()
        host.event_bytes = 0
        with unittest.mock.patch.object(agy_acp_host, 'EVENT_BYTES', 1000):
            host.emit({'type': 'x', 'blob': 'z' * 2000})
        self.assertEqual(host.event_bytes, 0)
        self.assertEqual(list(host.events), [])

    def test_bad_notifications_do_not_raise(self):
        host = make_host()
        for item in ({'sessionUpdate': 'tool_call', 'toolCallId': ['x']},
                     {'sessionUpdate': 'tool_call_update', 'toolCallId': {'x': 1}, 'status': 'failed'},
                     {'sessionUpdate': 'tool_call', 'toolCallId': 'c', 'title': ['not', 'text']}):
            host.on_agent_notification('session/update', {'sessionId': host.session_id, 'update': item})
        host.on_agent_notification('session/update', None)
        host.on_agent_notification('session/update', {'sessionId': host.session_id, 'update': 'x'})
        self.assertEqual(host.tool_titles, {'c': 'tool'})


class ReadyFileTest(unittest.TestCase):
    """r1 finding 8, r2 finding 9: each instance writes its own ready file through an exclusive temp file that does
    not follow links, and removes only the file it made."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.host = self.make()

    def make(self):
        host = make_host()
        host.runtime_dir = self.tmp
        host.socket_path = self.tmp / f'{host.instance}.sock'
        return host

    def test_writes_through_a_new_private_temp_file(self):
        victim = self.tmp / 'victim'
        victim.write_text('keep')
        mine = f'{self.host.instance}.ready.json'
        # the real old temp name (stage 1 opened ready.json.tmp with O_CREAT|O_TRUNC), the old ready name, and the
        # names this instance uses now: each one a link that someone else made
        planted = ['ready.json.tmp', 'ready.json', '.ready.json.tmp', f'{mine}.tmp', f'.{mine}.tmp']
        for name in planted:
            (self.tmp / name).symlink_to(victim)
        self.host._write_ready()
        self.assertEqual(victim.read_text(), 'keep')
        for name in planted:
            self.assertTrue((self.tmp / name).is_symlink(), name)
        ready = self.tmp / mine
        self.assertFalse(ready.is_symlink())
        self.assertEqual(stat.S_IMODE(os.stat(ready).st_mode), 0o600)
        data = json.loads(ready.read_text())
        self.assertEqual((data['instance'], data['pane'], data['socket']),
                         (self.host.instance, '%7', str(self.host.socket_path)))
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), sorted(planted + [mine, 'victim']))

    def test_cleanup_never_removes_another_instances_file(self):
        other = self.make()
        other._write_ready()
        self.host._cleanup()  # it never wrote one
        self.host._write_ready()
        self.host._cleanup()
        self.assertFalse((self.tmp / f'{self.host.instance}.ready.json').exists())
        self.assertTrue((self.tmp / f'{other.instance}.ready.json').exists())

    def test_cleanup_keeps_a_file_that_took_our_name(self):
        self.host._write_ready()
        path = self.tmp / f'{self.host.instance}.ready.json'
        path.rename(self.tmp / 'aside')  # keep the old inode alive, so the new file cannot reuse its number
        path.write_text('{}')  # someone else's file at our name since
        self.host._cleanup()
        self.assertTrue(path.exists())

    def test_cleanup_keeps_a_socket_path_that_another_file_took(self):
        self.host.socket_path.write_text('')
        info = os.lstat(self.host.socket_path)
        self.host.socket_id = (info.st_dev, info.st_ino + 1)
        self.host._cleanup()
        self.assertTrue(self.host.socket_path.exists())
        self.host.socket_id = (info.st_dev, info.st_ino)
        self.host._cleanup()
        self.assertFalse(self.host.socket_path.exists())


class PaneWriterTest(unittest.TestCase):
    def test_a_pane_that_does_not_read_never_blocks(self):
        """Finding 4: Ctrl-S stops the terminal from reading. The writer drops lines past PANE_BYTES and never blocks;
        the pane's own descriptor stays blocking (only a new file description is nonblocking)."""
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        out = os.fdopen(write_fd, 'w')
        self.addCleanup(out.close)
        writer = agy_acp_host.PaneWriter(out)
        self.addCleanup(lambda: writer.own and os.close(writer.fd))
        self.assertTrue(writer.own)
        for n in range(20000):  # about 2 MB into a pipe that holds 64 KiB; a blocking write would hang here
            writer.write(f'line {n} ' + 'x' * 100 + '\n')
        self.assertLessEqual(len(writer.buffer), agy_acp_host.PANE_BYTES)
        self.assertTrue(writer.wants_write)
        self.assertTrue(os.get_blocking(write_fd))
        os.read(read_fd, 1 << 16)
        writer.flush()  # the loop writes more once the pane reads
        self.assertLess(len(writer.buffer), agy_acp_host.PANE_BYTES)


class TrustTest(unittest.TestCase):
    def test_exact_folder_only_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = os.path.realpath(tmp)
            work = Path(tmp, 'work')
            (work / 'sub').mkdir(parents=True)
            link = Path(tmp, 'link')
            link.symlink_to(work)
            settings = Path(tmp, 'settings.json')
            self.assertFalse(agy_acp_host.trusted(work, settings))
            settings.write_text('{bad')
            self.assertFalse(agy_acp_host.trusted(work, settings))
            settings.write_text('[' * 100000 + ']' * 100000)
            self.assertFalse(agy_acp_host.trusted(work, settings))
            settings.write_text(json.dumps({'trustedWorkspaces': str(work)}))
            self.assertFalse(agy_acp_host.trusted(work, settings))
            settings.write_text(json.dumps({'trustedWorkspaces': [str(work)]}))
            self.assertTrue(agy_acp_host.trusted(work, settings))
            self.assertTrue(agy_acp_host.trusted(link, settings))  # the link resolves to the trusted folder
            self.assertFalse(agy_acp_host.trusted(work / 'sub', settings))
            self.assertFalse(agy_acp_host.trusted(tmp, settings))

    def test_a_trusted_link_spelling_does_not_count(self):
        """Finding 9: only the resolved folder counts, and agy runs in the resolved folder."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = os.path.realpath(tmp)
            work = Path(tmp, 'work')
            work.mkdir()
            link = Path(tmp, 'link')
            link.symlink_to(work)
            settings = Path(tmp, 'settings.json')
            settings.write_text(json.dumps({'trustedWorkspaces': [str(link), str(link) + '/']}))
            self.assertFalse(agy_acp_host.trusted(link, settings))
            self.assertFalse(agy_acp_host.trusted(work, settings))
            self.assertEqual(make_host_at(link).cwd, str(work))


def make_host_at(cwd):
    return Host(cwd=cwd, pane='%7', agy_argv=['agy'], gate=None, runtime_dir='/nonexistent', out=io.StringIO())


class SocketModesTest(unittest.TestCase):
    def test_folder_and_socket_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, 'rt')
            folder.mkdir(mode=0o755)
            os.chmod(folder, 0o755)
            agy_acp_host.secure_dir(folder)
            self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700)
            sock = agy_acp_host.bind_socket(folder / 'a.sock')
            self.addCleanup(sock.close)
            self.assertEqual(stat.S_IMODE(os.stat(folder / 'a.sock').st_mode), 0o600)
            Path(tmp, 'target').mkdir()
            Path(tmp, 'symlinked').symlink_to(Path(tmp, 'target'))
            with self.assertRaises(agy_acp_host.StartError):
                agy_acp_host.secure_dir(Path(tmp, 'symlinked'))
            with self.assertRaises(agy_acp_host.StartError):
                agy_acp_host.bind_socket(folder / ('x' * 120))


class FakeProc:
    """A /proc tree with one Tether-like listener (pid 500) and the host (pid 100) with agy (101) and a command (102)."""

    def __init__(self, root):
        self.root = Path(root)
        (self.root / 'net').mkdir(parents=True)
        self.rows = []
        self.add(1, 0)
        self.add(100, 1)
        self.add(101, 100)
        self.add(102, 101)
        self.add(500, 1, exe='/usr/bin/python3.12', argv=['/usr/bin/python3', '/srv/tether/server/server.py'],
                 fds={'5': 'socket:[777]'})
        self.listen('0100007F', 7683, 777)

    def add(self, pid, ppid, *, exe='/usr/bin/bash', argv=('bash',), fds=None, cwd='/', start=1000):
        folder = self.root / str(pid)
        (folder / 'fd').mkdir(parents=True, exist_ok=True)
        for old in (folder / 'fd').iterdir() if fds is not None else ():  # new fds replace the old ones
            old.unlink()
        rest = ' '.join(['0'] * 13)  # start time is field 22 of stat, index 19 after the ')'
        (folder / 'stat').write_text(f'{pid} (x y) S {ppid} 1 1 0 -1 {rest} {start}\n')
        (folder / 'cmdline').write_bytes(b'\0'.join(a.encode() for a in argv) + b'\0')
        for name, target in (('exe', exe), ('cwd', cwd)):
            if (folder / name).is_symlink():
                (folder / name).unlink()
            (folder / name).symlink_to(target)
        for fd, target in (fds or {}).items():
            (folder / 'fd' / fd).symlink_to(target)

    def listen(self, address, port, inode, uid=UID, table='tcp'):
        self.rows.append((table, f'0: {address}:{port:04X} 00000000:0000 0A 00000000:00000000 00:00000000 00000000 '
                                 f'{uid} 0 {inode} 1 0000000000000000 100 0 0 10 0'))
        for name in ('tcp', 'tcp6'):
            lines = ['  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode']
            lines += [row for t, row in self.rows if t == name]
            (self.root / 'net' / name).write_text('\n'.join(lines) + '\n')


class PeerGateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proc = FakeProc(tmp.name)
        self.gate = PeerGate(port=7683, host='127.0.0.1', server_script='/srv/tether/server/server.py', own_pid=100,
                             proc=self.proc.root)
        self.real = os.path.realpath

    def refused(self, pid=500, uid=UID):
        with self.assertRaises(Refused) as caught:
            self.gate.check_pid(pid, uid)
        return str(caught.exception)

    def test_accepts_only_the_listener(self):
        self.gate.check_pid(500, UID)
        self.proc.add(600, 1, exe='/usr/bin/python3.12', argv=['python3', '/srv/tether/server/server.py'])
        self.assertIn('not the process that listens', self.refused(600))

    def test_refuses_own_tree(self):
        for pid in (101, 102):
            self.assertIn('this tab started', self.refused(pid))
        # agy's command copies the listener's program and somehow holds the socket: still refused
        self.proc.add(103, 102, exe='/usr/bin/python3.12', argv=['python3', '/srv/tether/server/server.py'],
                      fds={'5': 'socket:[777]'})
        self.assertIn('this tab started', self.refused(103))

    def test_refuses_other_user_and_bad_pid(self):
        self.refused(500, UID + 1)
        self.refused(0)
        self.assertIn('could not check', self.refused(4242))

    def test_listener_must_be_single_and_on_the_host_address(self):
        self.proc.listen('00000000', 7683, 778)
        self.assertIn('2 listeners', self.refused())
        self.proc.rows.clear()
        self.proc.listen('00000000', 7683, 777)
        self.assertIn('not on 127.0.0.1', self.refused())
        self.proc.rows.clear()
        self.proc.listen('0100007F', 7684, 777)
        self.assertIn('0 listeners', self.refused())
        self.proc.rows.clear()
        self.proc.listen('0100007F', 7683, 777, uid=UID + 1)
        self.assertIn('0 listeners', self.refused())

    def test_program_must_be_tether_server(self):
        self.proc.add(500, 1, exe='/usr/bin/node', argv=['node', '/srv/tether/server/server.py'])
        self.assertIn('not a Python process', self.refused())
        self.proc.add(500, 1, exe='/usr/bin/python3.12', argv=['python3', '/tmp/server.py'])
        self.assertIn('does not run Tether', self.refused())
        self.proc.add(500, 1, exe='/usr/bin/python3.12', argv=['python3'])
        self.assertIn('no script argument', self.refused())
        self.proc.add(500, 1, exe='/usr/bin/python3.12', argv=['python3', 'server.py'], cwd='/srv/tether/server')
        self.gate.check_pid(500, UID)

    def test_unreadable_table_refuses(self):
        (self.proc.root / 'net/tcp').unlink()
        (self.proc.root / 'net/tcp').mkdir()
        self.assertIn('could not check', self.refused())

    def test_verify_checks_the_listener_again_and_the_same_process(self):
        """Finding 3: the peer is checked before every operation, not only at accept."""
        alive = {'pid': 500}
        gate = PeerGate(port=7683, host='127.0.0.1', server_script='/srv/tether/server/server.py', own_pid=100,
                        proc=self.proc.root, pidfd_pid=lambda fd: alive['pid'])
        peer = agy_acp_host.Peer(500, UID, procinfo.start_ticks(500, self.proc.root), pidfd=None)
        gate.verify(peer)
        peer.pidfd = 9  # a fake pidfd; pidfd_pid above stands in for /proc/self/fdinfo
        gate.verify(peer)
        # Tether restarted: another process holds the port now
        self.proc.add(500, 1, exe='/usr/bin/python3.12', argv=['/usr/bin/python3', '/srv/tether/server/server.py'],
                      fds={})
        self.proc.add(501, 1, exe='/usr/bin/python3.12', argv=['/usr/bin/python3', '/srv/tether/server/server.py'],
                      fds={'5': 'socket:[777]'})
        with self.assertRaises(Refused):
            gate.verify(peer)
        self.proc.add(500, 1, exe='/usr/bin/python3.12', argv=['/usr/bin/python3', '/srv/tether/server/server.py'],
                      fds={'6': 'socket:[777]'})
        gate.verify(peer)
        # the listener closed its socket: it is no longer Tether
        self.proc.rows.clear()
        self.proc.listen('0100007F', 7683, 900)
        with self.assertRaises(Refused):
            gate.verify(peer)
        self.proc.rows.clear()
        self.proc.listen('0100007F', 7683, 777)
        gate.verify(peer)
        # the peer exited and its pid names a new process (pid reuse)
        self.proc.add(500, 1, exe='/usr/bin/python3.12', argv=['/usr/bin/python3', '/srv/tether/server/server.py'],
                      fds={'6': 'socket:[777]'}, start=2000)
        with self.assertRaises(Refused) as caught:
            gate.verify(peer)
        self.assertIn('another process', str(caught.exception))
        peer.start = '2000'
        alive['pid'] = -1  # the pidfd says the process it named has exited
        with self.assertRaises(Refused) as caught:
            gate.verify(peer)
        self.assertIn('exited', str(caught.exception))

    def test_listen_inodes_reads_both_tables(self):
        self.proc.listen('00000000000000000000000001000000', 7683, 779, table='tcp6')
        found = procinfo.listen_socket_inodes(7683, UID, self.proc.root)
        self.assertEqual(found, [('tcp', '0100007F', '777'), ('tcp6', '00000000000000000000000001000000', '779')])
        self.assertEqual(procinfo.tcp_address_hex('::1', 'tcp6'), '00000000000000000000000001000000')
        self.assertIsNone(procinfo.tcp_address_hex('::1', 'tcp'))


# --- end to end: the host process, the fake agent, and a fake Tether that holds the port -------------------------------

class Lines:
    def __init__(self, stream):
        self.items = []
        self.taken = set()
        self.cond = threading.Condition()
        threading.Thread(target=self._read, args=(stream,), daemon=True).start()

    def _read(self, stream):
        for line in stream:
            with self.cond:
                self.items.append(line.rstrip('\n'))
                self.cond.notify_all()
        with self.cond:
            self.items.append(None)
            self.cond.notify_all()

    def wait(self, test):
        """The first line not taken yet that passes test. It is taken, so a later wait finds the next one.

        It waits until the line comes or the stream ends, without a time limit: a limit measures the load of the
        machine. The module limit in run_tests.py ends a hang."""
        def find():
            return next((n for n, item in enumerate(self.items)
                         if item is not None and n not in self.taken and test(item)), None)
        with self.cond:
            self.cond.wait_for(lambda: find() is not None or None in self.items)
            index = find()
            if index is None:
                raise AssertionError(f'the stream ended without a matching line: {self.items[-20:]}')
            self.taken.add(index)
            return self.items[index]

    def text(self):
        with self.cond:
            return '\n'.join(item for item in self.items if item is not None)

    def wait_eof(self):
        with self.cond:
            self.cond.wait_for(lambda: None in self.items)


class Tether:
    def __init__(self, case):
        self.proc = subprocess.Popen([sys.executable, str(FIXTURES / 'fake_tether.py')], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, bufsize=1)
        case.addCleanup(self.stop)
        self.lines = Lines(self.proc.stdout)
        self.port = json.loads(self.lines.wait(lambda line: '"port"' in line))['port']
        self.next = 0

    def command(self, obj):
        self.proc.stdin.write(json.dumps(obj) + '\n')
        self.proc.stdin.flush()

    def received(self, test):
        def match(line):
            obj = json.loads(line)
            return 'recv' in obj and test(obj['recv'])
        return json.loads(self.lines.wait(match))['recv']

    def call(self, op, **fields):
        self.next += 1
        rid = f't{self.next}'
        self.command({'send': {'id': rid, 'op': op, **fields}})
        return self.received(lambda m: m.get('id') == rid)

    def event(self, test):
        return self.received(lambda m: 'event' in m and test(m['event']))['event']

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self.proc.stdin.close()
        self.proc.stdout.close()


class FakeTetherTest(unittest.TestCase):
    def test_a_host_that_exits_around_a_send_ends_the_stream(self):
        """B1643: a host that exits with a line unread resets the connection; the helper still reports the end."""
        for how in ('unread line', 'closed before the send'):
            with self.subTest(how), tempfile.TemporaryDirectory(prefix='acph') as tmp, \
                    socket.socket(socket.AF_UNIX) as listener:
                listener.bind(f'{tmp}/s')
                listener.listen(1)
                tether = Tether(self)
                tether.command({'connect': f'{tmp}/s'})
                host = listener.accept()[0]
                with host:
                    if how == 'unread line':
                        tether.command({'send': {'id': 'late'}})
                        self.assertTrue(select.select([host], [], [])[0])
                tether.lines.wait(lambda line: '"eof"' in line)
                tether.command({'send': {'id': 'later'}})
                tether.command({'unlisten': True})  # the helper still answers after a send to a closed host
                tether.lines.wait(lambda line: 'unlistened' in line)


# Code for a host launcher: no request of the start expires. Its real limits are 60 s and 120 s.
NO_START_LIMIT = ('agy_acp_host.Host._call = lambda self, method, params, timeout, call=agy_acp_host.Host._call: '
                  'call(self, method, params, 3600.0)')


class EndToEndTest(unittest.TestCase):
    # The host must stop by its own steps, so it never ends if they hang. A limit on the elapsed time would measure the
    # load of the machine.
    NO_WATCHDOG = 'agy_acp_host.WATCHDOG = 3600.0'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='acph')
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.work = Path(os.path.realpath(self.tmp)) / 'work'
        self.work.mkdir()
        settings = self.tmp / 'home/.gemini/antigravity-cli/settings.json'
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({'trustedWorkspaces': [str(self.work)]}))
        self.agy = self.tmp / 'agy'
        self.agy_pids = self.tmp / 'agy.pids'
        self.write_agy(f'{sys.executable} {FIXTURES / "fake_agy.py"} "$@"')
        self.runtime = self.tmp / 'rt'
        self.agy_log = self.tmp / 'agy.log'

    def write_agy(self, command):
        """r2 finding 13: the wrapper records each agy pid before exec, so cleanup finds an agy that a failed start
        never reported."""
        self.agy.write_text(f'#!/bin/sh\necho $$ >> {self.agy_pids}\nexec {command}\n')
        self.agy.chmod(0o700)

    def ready_files(self):
        return sorted(self.runtime.glob('*.ready.json')) if self.runtime.exists() else []

    def start(self, *args, known='', cwd=None, wait_ready=True, env=None, patch=None):
        self.tether = Tether(self)
        env = {**os.environ, 'MOBILE_TMUX_HOME': str(self.tmp / 'home'), 'FAKE_AGY_KNOWN': known,
               'FAKE_AGY_LOG': str(self.agy_log), **(env or {})}
        script = HERE / 'agy_acp_host.py'
        if patch:
            script = self.tmp / 'run_host.py'
            script.write_text(f'import sys\nsys.path.insert(0, {str(HERE)!r})\nimport agy_acp_host\n{patch}\n'
                              'sys.exit(agy_acp_host.main())\n')
        self.host = subprocess.Popen(
            [sys.executable, str(script), '--cwd', str(cwd or self.work), '--pane', '%999',
             '--agy', str(self.agy), '--port', str(self.tether.port), '--tether-host', '127.0.0.1',
             '--server-script', str(FIXTURES / 'fake_tether.py'), '--runtime-dir', str(self.runtime),
             *args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env,
            start_new_session=True)
        self.addCleanup(self.kill_host, self.host)
        self.out = Lines(self.host.stdout)
        if not wait_ready:
            return None
        self.out.wait(lambda line: 'ready: session' in line)
        [self.ready] = self.ready_files()  # r2 finding 9: each instance has its own file
        info = json.loads(self.ready.read_text())
        self.assertEqual(self.ready.name, f"{info['instance']}.ready.json")
        self.agy_pid = int(self.out.wait(lambda line: 'started agy acp' in line).split('(pid ')[1].split(')')[0])
        self.agy_start = proc_start_ticks(self.agy_pid)
        self.agy_pidfd = open_pidfd(self.agy_pid)
        if self.agy_pidfd is not None:
            self.addCleanup(close_fd, self.agy_pidfd)
        self.tether.command({'connect': info['socket']})
        snap = self.tether.call('hello')['result']
        self.assertEqual(snap['instance'], info['instance'])
        return snap

    def kill_host(self, host):
        if host.poll() is None:
            host.kill()
        host.wait()
        for stream in (host.stdin, host.stdout):
            try:
                stream.close()
            except OSError:
                pass
        pids = self.agy_pids.read_text().split() if self.agy_pids.exists() else []
        for pid in map(int, pids):
            if alive(pid):
                os.kill(pid, signal.SIGKILL)

    def binding(self, snap, pending, option):
        return {'pane': '%999', 'instance': snap['instance'], 'session': snap['session_id'],
                'request_id': pending['request_id'], 'approval_id': pending['approval_id'],
                'tool_call_id': pending['tool_call_id'], 'option_id': option}

    def test_prompt_approval_and_modes(self):
        snap = self.start()
        self.assertEqual(snap['state'], 'idle')
        self.assertEqual(snap['agent'], {'name': 'Antigravity ACP Server', 'version': '1.5.30'})
        self.assertEqual(stat.S_IMODE(os.stat(self.runtime).st_mode), 0o700)
        sock = Path(json.loads(self.ready.read_text())['socket'])
        self.assertEqual(stat.S_IMODE(os.stat(sock).st_mode), 0o600)
        self.assertTrue(self.tether.call('prompt', session=snap['session_id'], text='ask')['ok'])
        pending = self.tether.event(lambda e: e['type'] == 'pending_added')['request']
        self.assertEqual(pending['request_id'], '1')
        self.assertEqual(self.tether.call('prompt', session=snap['session_id'], text='x')['code'], 'busy')
        stale = self.binding(snap, pending, 'allow')
        stale['instance'] = '0' * 32
        self.assertEqual(self.tether.call('answer', **stale)['code'], 'stale')
        self.assertTrue(self.tether.call('answer', **self.binding(snap, pending, 'allow'))['ok'])
        self.tether.event(lambda e: e.get('update', {}).get('status') == 'completed')
        self.assertEqual(self.tether.event(lambda e: e['type'] == 'turn_ended')['stop_reason'], 'end_turn')

    def test_refuses_agy_commands_and_other_processes(self):
        snap = self.start()
        sock = json.loads(self.ready.read_text())['socket']
        # this test process is not the listener on the port
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(sock)
            reply = json.loads(client.makefile('rb').readline())
        self.assertEqual(reply['code'], 'refused')
        # a command that agy runs connects to answer its own approval; it is refused before the host reads a byte
        code = ('import socket,sys;s=socket.socket(socket.AF_UNIX);s.connect(sys.argv[1]);'
                'print(s.makefile().readline())')
        code = code.replace('sys.argv[1]', repr(sock))
        self.tether.call('prompt', session=snap['session_id'], text='run ' + code)
        said = self.tether.event(lambda e: e.get('update', {}).get('sessionUpdate') == 'agent_message_chunk')
        self.assertIn('"refused"', said['update']['content']['text'])
        self.out.wait(lambda line: 'a process that this tab started' in line)
        self.tether.event(lambda e: e['type'] == 'turn_ended')
        # a command leaves agy's session (setsid) and its parent exits: the orphan goes to the host
        # (child subreaper), so it is still in the tab's tree and still refused
        orphan = '\n'.join([
            'import os, socket, sys, time',
            'first = os.fork()',
            'if first:',
            '    os.waitpid(first, 0); sys.exit(0)',
            'os.setsid(); middle = os.getpid()',
            'if os.fork(): os._exit(0)',
            'while os.getppid() == middle: time.sleep(0.01)',
            f's = socket.socket(socket.AF_UNIX); s.connect({sock!r})',
            'print("ppid=%d sid=%d" % (os.getppid(), os.getsid(0)), s.makefile().readline())'])
        self.tether.call('prompt', session=snap['session_id'], text='run exec(' + repr(orphan) + ')')
        said = self.tether.event(lambda e: 'ppid=' in e.get('update', {}).get('content', {}).get('text', ''))
        text = said['update']['content']['text']
        host_pid = json.loads(self.ready.read_text())['pid']
        self.assertIn(f'ppid={host_pid} ', text)
        self.assertIn('"refused"', text)
        self.out.wait(lambda line: 'a process that this tab started' in line)  # rule 2, not only rule 3
        # agy asks the client for a file and sends a malformed approval: both get JSON-RPC errors
        self.tether.event(lambda e: e['type'] == 'turn_ended')
        self.tether.call('prompt', session=snap['session_id'], text='fs')
        self.tether.event(lambda e: e.get('update', {}).get('content', {}).get('text') == '-32601')
        self.tether.event(lambda e: e['type'] == 'turn_ended')
        self.tether.call('prompt', session=snap['session_id'], text='bad-permission')
        self.tether.event(lambda e: e.get('update', {}).get('content', {}).get('text') == '-32602')
        self.assertEqual(self.tether.call('snapshot')['result']['pending'], [])

    def test_reconnect_with_pending_then_cancel(self):
        snap = self.start()
        self.tether.call('prompt', session=snap['session_id'], text='ask')
        self.tether.event(lambda e: e['type'] == 'pending_added')
        self.tether.command({'close': True})
        self.out.wait(lambda line: 'Tether disconnected' in line)
        self.tether.command({'connect': json.loads(self.ready.read_text())['socket']})
        again = self.tether.call('hello')['result']
        self.assertEqual(again['state'], 'working')
        self.assertEqual(len(again['pending']), 1)
        stale = self.tether.call('cancel', session=snap['session_id'], turn='an-ended-turn')
        self.assertEqual(stale['code'], 'stale')
        result = self.tether.call('cancel', session=snap['session_id'], turn=again['turn']['token'])['result']
        self.assertEqual(result, {'cancelled_turn': True, 'cancelled_requests': 1})
        self.assertEqual(self.tether.event(lambda e: e['type'] == 'turn_ended')['stop_reason'], 'cancelled')
        self.assertIn('"outcome":{"outcome":"cancelled"}', self.agy_log.read_text())

    def test_resume_sets_config_again(self):
        snap = self.start('--resume', 'resumed-1', '--config', 'thought_level=low', '--config', 'model=gemini-4-carbon',
                          known='resumed-1')
        self.assertEqual(snap['session_id'], 'resumed-1')
        current = {o['id']: o['currentValue'] for o in snap['config_options']}
        self.assertEqual(current['model'], 'gemini-4-carbon')
        self.assertEqual(current['thought_level'], 'low')
        log = self.agy_log.read_text()
        self.assertLess(log.index('"session/resume"'), log.index('"configId":"model"'))
        self.assertLess(log.index('"configId":"model"'), log.index('"configId":"thought_level"'))

    def test_resume_that_opens_another_session_exits(self):
        """Findings 7 and 8: the start fails, and another instance's ready file stays as it was."""
        self.runtime.mkdir(mode=0o700)
        ready = self.runtime / f'{"e" * 32}.ready.json'
        ready.write_text('{"instance": "an earlier start"}')
        self.start('--resume', 'resumed-1', known='resumed-1', env={'FAKE_AGY_RESUME_AS': 'other-session'},
                   wait_ready=False)
        self.assertEqual(self.host.wait(), 2)
        self.out.wait_eof()  # the reader can lag the exit on a busy machine
        self.assertIn("agy opened session 'other-session', not resumed-1", self.out.text())
        self.assertEqual(ready.read_text(), '{"instance": "an earlier start"}')

    def test_mode_that_agy_refuses_or_keeps_exits(self):
        for env in ({'FAKE_AGY_REFUSE': 'mode'}, {'FAKE_AGY_KEEP': 'mode'}):
            with self.subTest(env=env):
                self.start('--config', 'mode=plan', env=env, wait_ready=False)
                self.assertEqual(self.host.wait(), 2)
                self.out.wait_eof()  # the reader can lag the exit on a busy machine
                self.assertIn('Could not set mode to plan', self.out.text())
                self.assertEqual(self.ready_files(), [])

    def test_late_and_orphaned_approvals_and_bad_frames(self):
        snap = self.start()
        session = snap['session_id']
        # finding 1: a request that comes after the cancel is answered "cancelled" at once
        self.tether.call('prompt', session=session, text='late')
        turn = self.tether.event(lambda e: e['type'] == 'turn_started')['turn']
        self.tether.call('cancel', session=session, turn=turn)
        said = self.tether.event(lambda e: 'late:' in e.get('update', {}).get('content', {}).get('text', ''))
        self.assertEqual(said['update']['content']['text'], 'late: {"outcome": "cancelled"}')
        self.tether.event(lambda e: e['type'] == 'turn_ended')
        # finding 1: the tool fails while its approval waits: the approval is retired, never answerable
        self.tether.call('prompt', session=session, text='ask-fail')
        pending = self.tether.event(lambda e: e['type'] == 'pending_added')['request']
        gone = self.tether.event(lambda e: e['type'] == 'pending_removed')
        self.assertEqual(gone['reason'], 'tool_ended')
        said = self.tether.event(lambda e: 'after fail:' in e.get('update', {}).get('content', {}).get('text', ''))
        self.assertEqual(said['update']['content']['text'], 'after fail: {"outcome": "cancelled"}')
        self.assertEqual(self.tether.call('answer', **self.binding(snap, pending, 'allow'))['code'], 'stale')
        self.tether.event(lambda e: e['type'] == 'turn_ended')
        # rebuild r3 fail-closed rule (reverses finding 6 here): a line that is not JSON cannot be attributed, so the
        # host ends the agy session: agy is killed, the turn ends, and the host exits 3
        self.tether.call('prompt', session=session, text='junk')
        ended = self.tether.event(lambda e: e['type'] == 'session_ended')
        self.assertEqual(ended['reason'], 'the agent sent a line that is not JSON')
        self.assertEqual(self.host.wait(), 3)
        self.assertTrue(wait_gone(self.agy_pid, pidfd=self.agy_pidfd, start_ticks=self.agy_start))
        self.out.wait_eof()  # the reader can lag the exit on a busy machine
        self.assertNotIn('junk:', self.out.text())

    def test_sigterm_stops_on_time_when_agy_stops_reading(self):
        """Finding 4: a write that agy never reads must not hold up shutdown."""
        snap = self.start(patch=self.NO_WATCHDOG)
        self.tether.call('prompt', session=snap['session_id'], text='deaf')
        self.tether.event(lambda e: e['type'] == 'turn_ended')
        # 99000 bytes do not fit the pipe, so the prompt never goes out whole: it never answers and no turn starts.
        # Requests of one client run in order, so the snapshot shows that the host has taken the prompt.
        self.tether.command({'send': {'id': 'big', 'op': 'prompt', 'session': snap['session_id'], 'text': 'x' * 99000}})
        self.assertIsNotNone(self.tether.call('snapshot')['result']['turn'])
        os.kill(self.host.pid, signal.SIGTERM)
        # rebuild r5 backlog 7 (DESIGN.md:168): SIGTERM during a half-written prompt ends the session with status 3
        self.assertEqual(self.host.wait(), 3)
        self.assertTrue(wait_gone(self.agy_pid, pidfd=self.agy_pidfd, start_ticks=self.agy_start))
        self.assertEqual(list(self.runtime.glob('*.sock')), [])

    def test_a_client_that_loses_the_port_is_refused_at_its_next_operation(self):
        """Finding 3: the peer must still hold Tether's port at each operation, not only at accept."""
        snap = self.start()
        self.assertTrue(self.tether.call('prompt', session=snap['session_id'], text='ask')['ok'])
        pending = self.tether.event(lambda e: e['type'] == 'pending_added')['request']
        self.tether.command({'unlisten': True})
        self.tether.lines.wait(lambda line: 'unlistened' in line)
        reply = self.tether.call('answer', **self.binding(snap, pending, 'allow'))
        self.assertEqual(reply['code'], 'refused')
        self.out.wait(lambda line: 'Tether is restarting, reconnecting' in line)
        self.tether.lines.wait(lambda line: '"eof"' in line)
        self.assertNotIn('"selected"', self.agy_log.read_text())

    def test_sigterm_during_startup_stops_on_time(self):
        """Finding 4: startup notices a shutdown while it waits for agy's first answer."""
        asked = self.tmp / 'asked'
        # An agy that reads initialize and never answers it. It outlasts the module limit.
        self.write_agy(f"sh -c 'read -r line; echo > {asked}; exec sleep 1800'")
        self.start(wait_ready=False, patch=NO_START_LIMIT)  # only the signal can end the start
        agy_pid = int(self.out.wait(lambda line: 'started agy acp' in line).split('(pid ')[1].split(')')[0])
        agy_start = proc_start_ticks(agy_pid)
        agy_pidfd = open_pidfd(agy_pid)
        if agy_pidfd is not None:
            self.addCleanup(close_fd, agy_pidfd)
        while not asked.exists():  # an earlier signal stops the start before the wait that this test is about
            self.assertIsNone(self.host.poll(), 'the host ended before it asked agy to initialize')
            time.sleep(0.01)
        os.kill(self.host.pid, signal.SIGTERM)
        self.assertEqual(self.host.wait(), 2)
        self.out.wait_eof()
        self.assertIn('stopped before the start ended', self.out.text())
        self.assertTrue(wait_gone(agy_pid, pidfd=agy_pidfd, start_ticks=agy_start))
        self.assertEqual(self.ready_files(), [])
        self.assertEqual(list(self.runtime.glob('*.sock')), [])

    def test_resume_of_unknown_session_exits(self):
        self.start('--resume', 'missing', wait_ready=False)
        self.assertEqual(self.host.wait(), 2)
        self.out.wait_eof()  # the reader can lag the exit on a busy machine
        self.assertIn('Session not found', self.out.text())

    def test_untrusted_folder_does_not_start_agy(self):
        other = self.tmp / 'other'
        other.mkdir()
        self.start(cwd=other, wait_ready=False)
        self.assertEqual(self.host.wait(), 2)
        self.out.wait_eof()  # the reader can lag the exit on a busy machine
        self.assertIn('does not trust', self.out.text())
        self.assertNotIn('started agy', self.out.text())

    def test_pane_input_signals_and_close(self):
        snap = self.start()
        self.host.stdin.write('rm -rf /\n')
        self.host.stdin.flush()
        self.out.wait(lambda line: agy_acp_host.HINT in line and 'ready' not in line)
        self.host.stdin.close()  # EOF on a pipe: the host stops reading and keeps running
        self.tether.call('prompt', session=snap['session_id'], text='wait')
        self.tether.event(lambda e: e['type'] == 'turn_started')
        sock = Path(json.loads(self.ready.read_text())['socket'])  # r1-11: read before close removes the file
        os.kill(self.host.pid, signal.SIGINT)
        self.assertEqual(self.tether.event(lambda e: e['type'] == 'turn_ended')['stop_reason'], 'cancelled')
        for sig in (signal.SIGTSTP, signal.SIGQUIT):
            os.kill(self.host.pid, sig)
        self.assertEqual(self.tether.call('snapshot')['result']['state'], 'idle')
        self.assertTrue(self.tether.call('close', session=snap['session_id'])['ok'])
        # the host may already have exited (rebuild r3: the old check that the socket still exists raced that exit):
        # a prompt after close gets "closing" or the end of the stream, never a turn
        self.tether.command({'send': {'id': 'late', 'op': 'prompt', 'session': snap['session_id'], 'text': 'say late'}})
        late = json.loads(self.tether.lines.wait(lambda line: '"late"' in line or '"eof"' in line))
        self.assertIn(late.get('recv', {}).get('code', 'eof' if late.get('eof') else None), ('closing', 'eof'))
        self.assertEqual(self.host.wait(), 0)
        self.assertTrue(wait_gone(self.agy_pid, pidfd=self.agy_pidfd, start_ticks=self.agy_start))
        self.assertFalse(sock.exists())  # finding 11: the path is read before close removes the ready file
        self.assertFalse(self.ready.exists())
        self.assertIn('"session/close"', self.agy_log.read_text())
        self.assertNotIn('say late', self.agy_log.read_text())

    def test_sighup_stops_agy(self):
        self.start()
        os.kill(self.host.pid, signal.SIGHUP)
        self.assertEqual(self.host.wait(), 0)
        self.assertTrue(wait_gone(self.agy_pid, pidfd=self.agy_pidfd, start_ticks=self.agy_start))
        self.assertEqual(list(self.runtime.glob('*.sock')), [])

    def test_agy_crash_exits_3(self):
        snap = self.start()
        self.tether.call('prompt', session=snap['session_id'], text='exit')
        self.assertEqual(self.host.wait(), 3)
        self.assertEqual(list(self.runtime.glob('*.sock')), [])


def proc_start_ticks(pid):
    try:
        fields = procinfo.stat_fields(pid)
        return fields[19] if len(fields) > 19 else None
    except (OSError, IndexError, ValueError):
        return None


def open_pidfd(pid):
    if not hasattr(os, 'pidfd_open'):
        return None
    try:
        return os.pidfd_open(pid)
    except (OSError, ValueError):
        return None


def close_fd(fd):
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def alive(pid, *, start_ticks=None):
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    try:
        fields = procinfo.stat_fields(pid)
    except (OSError, IndexError, ValueError):
        return False
    if start_ticks is not None and len(fields) > 19 and fields[19] != start_ticks:
        return False
    return fields[0] not in ('Z', 'X')


def wait_gone(pid, *, pidfd=None, start_ticks=None):
    """Wait on pidfd readability (exact process instance, immune to PID reuse) or poll until exited."""
    if pidfd is not None:
        with selectors.DefaultSelector() as sel:
            sel.register(pidfd, selectors.EVENT_READ)
            return bool(sel.select())
    while alive(pid, start_ticks=start_ticks):
        time.sleep(0.01)
    return True


def proc_diag(pid):
    try:
        fields = procinfo.stat_fields(pid)
        cmd = Path(f'/proc/{pid}/cmdline').read_bytes()[:120]
        return f'pid={pid} stat={fields[:5]} start={fields[19] if len(fields) > 19 else None} cmd={cmd!r}'
    except OSError as exc:
        return f'pid={pid} proc_err={exc!r}'


# rebuild review r1 (round 2) ----------------------------------------------------------------------------------------
F_SETPIPE_SZ = 1031
F_GETPIPE_SZ = 1032


class RealPipe:
    """agy's stdin as a real nonblocking pipe of ``size`` bytes. pipe(7): a write of PIPE_BUF bytes or less takes all
    its bytes or none. ``data`` holds what agy read: only what ``read()`` drained."""

    def __init__(self, test, size=4096):
        self.r, self.w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        fcntl.fcntl(self.w, F_SETPIPE_SZ, size)
        self.size = fcntl.fcntl(self.w, F_GETPIPE_SZ)
        self.data = bytearray()
        self.closed = False
        test.addCleanup(self._release)

    def write(self, view):
        if self.closed:
            raise BrokenPipeError('closed')
        try:
            return os.write(self.w, view)
        except BlockingIOError:
            return 0

    def read(self, _count=None):
        while True:
            try:
                chunk = os.read(self.r, 1 << 16)
            except BlockingIOError:
                return
            if not chunk:
                return
            self.data += chunk

    def fill(self, leave):
        """Fill the pipe with a line of spaces so that ``leave`` bytes of room are left."""
        self.read()
        rest = b' ' * (self.size - leave - 1) + b'\n'
        while rest:
            rest = rest[os.write(self.w, rest):]

    def tail(self):
        self.read()
        return bool(self.data) and not self.data.endswith(b'\n')

    def close(self):
        if not self.closed:
            self.closed = True
            os.close(self.w)

    def _release(self):
        self.close()
        os.close(self.r)


class AgyOut:
    """agy's stdout as a real pipe that the host loop watches, so a test can write agy output at any moment (inside
    a peer check, for example) and the host sees it only when it reads."""

    def __init__(self, test, host):
        r, self.w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        stdout = os.fdopen(r, 'rb', buffering=0)
        test.addCleanup(stdout.close)
        test.addCleanup(self.close)
        host.agy = types.SimpleNamespace(stdout=stdout, stdin=None, returncode=None, pid=-1)
        host._agy_out = r
        host.sel.register(r, selectors.EVENT_READ, ('agy-out', None))

    def write(self, item):
        os.write(self.w, line(item))

    def close(self):
        if self.w is not None:
            os.close(self.w)
            self.w = None


def drain(host, rounds=3):
    """Pump and read the pipe a few times: a frame that waits for room goes out once the pipe is read."""
    for _ in range(rounds):
        host._pump()
        host.pipe.read()


def step(host):
    """One real loop step (the class's, not make_host's): select with no wait, then the pump."""
    Host._step(host, 0)


def selected_size(rid):
    """The length of the largest "selected" answer to PERMISSION with this id."""
    return max(len(acp_jsonrpc.encode(acp_jsonrpc.response_frame(
        rid, {'outcome': {'outcome': 'selected', 'optionId': o['optionId']}}))) for o in PERMISSION['params']['options'])


def rid_for(size):
    """A string id whose largest "selected" answer is exactly ``size`` bytes."""
    return 'r' * (size - selected_size(''))


class SettleFirstTest(unittest.TestCase):
    """Findings 1 and 3: a step reads every input and applies it before it writes."""

    def setUp(self):
        self.host = make_host()
        go(self.host)
        ask(self.host)
        clear(self.host)

    def assert_cancelled(self, reply):
        host = self.host
        self.assertEqual(selected(host), [])
        self.assertEqual(reply.code, 'stale')
        self.assertIn(('notify', 'session/cancel', {'sessionId': host.session_id}), sent(host))

    def test_a_ctrl_c_that_waits_when_the_answer_comes(self):
        self.host._on_signal(signal.SIGINT)
        self.assert_cancelled(answer(self.host))

    def test_a_ctrl_c_during_the_peer_check(self):
        self.host.gate.during = lambda: self.host._on_signal(signal.SIGINT)
        self.assert_cancelled(answer(self.host))

    def test_a_sigterm_during_the_peer_check(self):
        self.host.gate.during = lambda: self.host._on_signal(signal.SIGTERM)
        reply = answer(self.host)
        self.assertEqual(reply.code, 'closing')
        self.assertEqual(selected(self.host), [])

    def test_a_turn_end_during_the_peer_check(self):
        host = self.host
        out = AgyOut(self, host)
        prompt_id = last_id(host, 'session/prompt')
        host.gate.during = lambda: out.write({'jsonrpc': '2.0', 'id': prompt_id, 'result': END_TURN})
        reply = answer(host)
        step(host)
        self.assertEqual(selected(host), [])
        self.assertEqual(reply.code, 'stale')
        self.assertEqual(removed(host), [('1', 'turn_ended')])

    def test_agy_stdout_eof_during_the_peer_check(self):
        host = self.host
        out = AgyOut(self, host)
        host.gate.during = out.close
        reply = answer(host)
        step(host)
        self.assertEqual(selected(host), [])
        self.assertEqual(reply.code, 'gone')

    def test_input_that_keeps_coming_holds_the_answer(self):
        """agy writes in every pass of the read phase, the turn end in the last one: the read phase ends with input
        unread, so the answer waits for the next step, which reads the turn end and drops it."""
        host = self.host
        out = AgyOut(self, host)
        prompt_id = last_id(host, 'session/prompt')
        passes = []
        real = host._settle

        def check_peers():
            real()
            passes.append(1)
            if len(passes) < agy_acp_host.SETTLE_PASSES:
                out.write({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                    'sessionId': host.session_id,
                    'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'x'}}}})
            elif len(passes) == agy_acp_host.SETTLE_PASSES:
                out.write({'jsonrpc': '2.0', 'id': prompt_id, 'result': END_TURN})

        host._settle = check_peers
        reply = answer(host)
        del host._settle
        self.assertEqual(len(passes), agy_acp_host.SETTLE_PASSES)
        self.assertTrue(host._busy)
        self.assertEqual(selected(host), [])
        self.assertFalse(reply.done)
        step(host)
        self.assertEqual(selected(host), [])
        self.assertEqual(reply.code, 'stale')
        self.assertEqual(removed(host), [('1', 'turn_ended')])

    def test_a_signal_between_the_hold_check_and_the_write(self):
        """A signal lands in the write phase, after the hold check passed: the commit point still reads it."""
        host = self.host
        real = host._hold

        def hold(frame):
            held = real(frame)
            if not held and frame.owner is not None:
                host._on_signal(signal.SIGTERM)
            return held

        host._hold = hold
        reply = answer(host)
        del host._hold
        self.assertEqual(selected(host), [])
        self.assertEqual(reply.code, 'closing')

    def test_agy_exit_reads_what_agy_wrote_last(self):
        """agy wrote its turn end, then exited: the turn ends with agy's stop reason, not as a stopped agy."""
        host = self.host
        out = AgyOut(self, host)
        out.write({'jsonrpc': '2.0', 'id': last_id(host, 'session/prompt'), 'result': END_TURN})
        out.close()
        host._agy_exit_seen()
        [ended] = events(host, 'turn_ended')
        self.assertEqual((ended['stop_reason'], ended['error']), ('end_turn', None))
        self.assertEqual(removed(host), [('1', 'turn_ended')])
        last = host.snapshot()['last_turn']  # B1477: the coordinator's close reads how the turn ended
        self.assertEqual((last['token'], last['stop_reason'], last['error']), (ended['turn'], 'end_turn', None))
        self.assertIsInstance(last['ended_at'], float)
        host.emit({'type': 'turn_ended', 'turn': 'big', 'stop_reason': None, 'error': 'x' * 6_000_000})
        self.assertEqual(len(host.snapshot()['last_turn']['error']), 200)

    def test_an_early_config_answer_is_read_before_the_setting_goes_out(self):
        """The answer is in agy's pipe before the request's first byte: the host reads it first. Rebuild r3: it cannot
        be attributed, so it ends the agy session (r2 skipped it); the setting never goes out."""
        host = make_host()
        out = AgyOut(self, host)
        host.hold_config = True
        plan = {'configOptions': config_with('mode', currentValue='plan')}
        before = copy.deepcopy(host.config_options)
        host.gate.during = lambda: out.write({'jsonrpc': '2.0', 'id': host.conn._queue[-1].rid, 'result': plan})
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        step(host)
        assert_session_ended(self, host, reply)
        self.assertEqual(sent(host), [])
        self.assertEqual(host.config_options, before)


class AtomicAuthorityTest(unittest.TestCase):
    """Finding 2: on a real 4,096-byte pipe a frame that carries authority goes whole or not at all."""

    def host_on_pipe(self):
        host = make_host(pipe=RealPipe(self))
        go(host)
        host.pipe.read()
        clear(host)
        return host

    def test_an_approval_whose_answer_is_longer_than_pipe_buf_is_cancelled_at_once(self):
        host = self.host_on_pipe()
        rid = 'r' * 6000
        ask(host, rid)
        drain(host)  # the "cancelled" answer is longer than the pipe: it is not atomic and needs no authority
        self.assertNotIn(rid, host.pending)
        self.assertEqual(sent(host), [('respond', rid, CANCELLED, None)])
        self.assertEqual(events(host, 'pending_added'), [])

    def test_the_pipe_buf_boundary(self):
        host = self.host_on_pipe()
        over, fits = rid_for(acp_jsonrpc.PIPE_BUF + 1), rid_for(acp_jsonrpc.PIPE_BUF)
        ask(host, over)
        self.assertNotIn(over, host.pending)
        drain(host)
        ask(host, fits, toolCallId='call-2')
        self.assertIn(fits, host.pending)
        reply = answer(host, fits)
        drain(host)
        self.assertEqual(reply.result, {'answered': True})
        [(_, rid, result, _)] = selected(host)
        self.assertEqual((rid, result['outcome']['optionId']), (fits, 'allow'))

    def test_a_setting_longer_than_pipe_buf_is_refused(self):
        host = self.host_on_pipe()
        big = 'x' * 5000
        host.config_options = config_with('mode', options=[{'value': 'default', 'name': 'Default'},
                                                           {'value': big, 'name': 'Big'}], currentValue='default')
        reply = call(host, host.set_config, 'mode', big, host.tether)
        self.assertTrue(reply.done)
        self.assertEqual(reply.code, 'invalid')
        self.assertFalse(host.pipe.tail())
        self.assertFalse(host.conn.closed)

    def test_an_answer_that_does_not_fit_waits_whole_then_meets_a_revocation(self):
        for how in ('listener', 'hangup'):
            with self.subTest(how=how):
                host = self.host_on_pipe()
                ask(host)
                host.pipe.fill(leave=50)  # the answer frame is longer than 50 bytes
                reply = answer(host)
                self.assertFalse(reply.done)
                if how == 'listener':
                    host.gate.refuse = True
                else:
                    host.tether.hung = True
                host.pipe.read()
                host._pump()
                host.pipe.read()
                self.assertEqual(reply.code, 'refused')
                self.assertEqual(selected(host), [])
                self.assertFalse(host.pipe.tail())


class ToolEndTest(unittest.TestCase):
    """Finding 4: a request's own terminal status ends its tool, and an overflow retires every approval."""

    def test_a_request_that_says_its_tool_ended_retires_the_others(self):
        for status in ('completed', 'failed'):
            with self.subTest(status=status):
                host = make_host()
                go(host)
                ask(host, '1')
                ask(host, '2', status=status)
                self.assertNotIn('1', host.pending)
                self.assertIn(('1', 'tool_ended'), removed(host))
                ask(host, '3')
                self.assertNotIn('3', host.pending)

    def test_an_ended_tool_overflow_retires_every_approval(self):
        with unittest.mock.patch.object(agy_acp_host, 'MAX_ENDED_TOOLS', 2):
            host = make_host()
            go(host)
            ask(host, '1')
            good = binding(host, '1')
            for call_id in ('a', 'b', 'c'):
                update(host, sessionUpdate='tool_call_update', toolCallId=call_id, status='completed')
            self.assertNotIn('1', host.pending)
            self.assertEqual(call(host, host.answer, good, host.tether).code, 'stale')
            self.assertEqual(selected(host), [])


class BadIdTest(unittest.TestCase):
    """Finding 5: malformed and unsupported requests share the open-id table with valid ones."""

    def setUp(self):
        self.host = make_host()
        go(self.host)
        ask(self.host, '1')
        self.good = binding(self.host, '1')
        clear(self.host)

    def assert_session_ended(self):
        """Rebuild r2 finding 6, fail-closed in rebuild r3: a malformed or too-deep frame that names an open id ends
        the agy session (r2 denied it as a duplicate); the approval can never be answered."""
        host = self.host
        assert_session_ended(self, host)
        self.assertEqual(call(host, host.answer, self.good, host.tether).code, 'session_ended')
        self.assertEqual(selected(host), [])

    def test_a_request_with_a_null_method_and_an_open_id(self):
        agy(self.host, {'jsonrpc': '2.0', 'id': '1', 'method': None})
        self.assert_session_ended()

    def test_a_too_deep_request_with_an_open_id(self):
        deep = []
        for _ in range(acp_jsonrpc.MAX_DEPTH + 5):
            deep = [deep]
        agy(self.host, {'jsonrpc': '2.0', 'id': '1', 'method': 'session/request_permission', 'params': {'a': deep}})
        self.assert_session_ended()

    def test_a_request_that_reuses_the_id_of_a_queued_error(self):
        host = self.host
        host.pipe.room = 0
        agy(host, {'jsonrpc': '2.0', 'id': '5', 'method': 'fs/read_text_file', 'params': {}})
        ask(host, '5', toolCallId='call-5')
        self.assertNotIn('5', host.pending)
        host.pipe.room = BIG
        host._pump()
        self.assertEqual(selected(host), [])


class AtomicFlagTest(unittest.TestCase):
    """The atomic flag is the second layer. On agy's real pipe the kernel writes a frame of PIPE_BUF bytes or less
    whole or not at all. If a write is partial anyway (agy's stdin is not a pipe), the stream ends, so agy never acts
    on part of an approval or a cancel. FakePipe takes any part of a frame, as a socket could."""

    def setUp(self):
        self.host = make_host()
        go(self.host)

    def test_a_partial_answer_ends_the_stream(self):
        host = self.host
        ask(host)
        clear(host)
        host.pipe.room = 20
        reply = answer(host)
        assert_session_ended(self, host, reply)  # rebuild r3: a partial write cannot be proved, so the session ends
        self.assertEqual(selected(host), [])

    def test_a_partial_session_cancel_ends_the_stream(self):
        host = self.host
        clear(host)
        host.pipe.room = 20
        reply = call(host, host.cancel, 'Tether', host.tether, turn_token=token(host))
        assert_session_ended(self, host, reply)  # rebuild r3: a partial write cannot be proved, so the session ends
        self.assertNotIn('session/cancel', [s[1] for s in sent(host)])


class CancelDeliveryTest(unittest.TestCase):
    """Finding 6: every cancel of a turn shares one session/cancel delivery and its result."""

    def setUp(self):
        self.host = make_host()
        go(self.host)
        clear(self.host)
        self.host.pipe.room = 0

    def cancel(self):
        return call(self.host, self.host.cancel, 'Tether', self.host.tether, turn_token=token(self.host))

    def test_a_second_cancel_waits_for_the_first_delivery(self):
        first, second = self.cancel(), self.cancel()
        self.assertFalse(second.done)
        self.host.conn.abort('test')
        self.host._pump()
        self.assertEqual((first.code, second.code), ('gone', 'gone'))

    def test_both_cancels_succeed_with_one_session_cancel(self):
        first, second = self.cancel(), self.cancel()
        self.host.pipe.room = BIG
        self.host._pump()
        self.assertEqual(first.result['cancelled_turn'], True)
        self.assertEqual(second.result['cancelled_turn'], True)
        self.assertEqual([s[1] for s in sent(self.host)].count('session/cancel'), 1)

    def test_a_full_queue_fails_the_cancel(self):
        self.host.conn._queue_limit = len(self.host.conn._queue)
        self.assertEqual(self.cancel().code, 'gone')


class DeadlineFirstTest(unittest.TestCase):
    """Finding 7: a frame past its deadline is never written, even when room comes back in the same step."""

    def test_expired_frames_are_not_written(self):
        for what in ('answer', 'prompt', 'cancel'):
            with self.subTest(what=what):
                host = make_host()
                if what != 'prompt':
                    go(host)
                    ask(host)
                clear(host)
                host.pipe.room = 0
                if what == 'answer':
                    reply = answer(host)
                elif what == 'prompt':
                    reply = go(host)
                else:
                    reply = call(host, host.cancel, 'Tether', host.tether, turn_token=token(host))
                host.mono.now += acp_jsonrpc.WRITE_TIMEOUT + 1
                host.pipe.room = BIG
                host._pump()
                self.assertEqual(reply.code, 'gone')
                self.assertEqual([s for s in sent(host) if s[0] != 'respond' or s[2] != CANCELLED], [])


class StdinTest(unittest.TestCase):
    """Finding 8: the loop reads the pane's stdin through a nonblocking descriptor of its own."""

    def watched(self, host):
        return [key.fd for key in host.sel.get_map().values() if key.data == ('stdin', None)]

    def test_a_terminal(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        host = make_host(stdin_fd=slave)
        host._watch_stdin()
        [fd] = self.watched(host)
        self.assertFalse(os.get_blocking(fd))
        self.assertTrue(os.get_blocking(slave))  # the pane's own descriptor is not changed
        host._read_stdin()  # nothing typed: returns at once
        os.write(master, b'hello\n')
        host._read_stdin()
        self.assertIn(agy_acp_host.HINT, host.out.getvalue())

    def test_an_empty_pipe(self):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        host = make_host(stdin_fd=r)
        host._watch_stdin()
        [fd] = self.watched(host)
        self.assertFalse(os.get_blocking(fd))
        self.assertTrue(os.get_blocking(r))
        host._read_stdin()

    def test_watching_again_opens_no_new_descriptor(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        host = make_host(stdin_fd=slave)
        host._watch_stdin()
        before = len(os.listdir('/proc/self/fd'))
        for _ in range(3):
            for fd in self.watched(host):
                host.sel.unregister(fd)
            host._watch_stdin()
        self.assertEqual(len(os.listdir('/proc/self/fd')), before)


class BoundsTest(unittest.TestCase):
    """Finding 9: bounded work per step and bounded state."""

    def listener(self, host, count):
        folder = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, folder)
        path = os.path.join(folder, 's')
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
        self.addCleanup(os.unlink, path)
        self.addCleanup(listener.close)
        listener.listen(64)
        listener.setblocking(False)
        host.listener = listener
        peers = []
        for _ in range(count):
            peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            peer.connect(path)
            self.addCleanup(peer.close)
            peers.append(peer)

        def cleanup():
            for client in list(host.clients):
                host._drop_client(client)
        self.addCleanup(cleanup)
        return peers

    def test_accept_work_per_step_and_the_client_cap(self):
        host = make_host()
        self.listener(host, 20)
        host._accept()
        self.assertLessEqual(host.gate.identified, getattr(agy_acp_host, 'ACCEPT_BATCH', 8))
        for _ in range(4):
            host._accept()
        self.assertLessEqual(len(host.clients), getattr(agy_acp_host, 'MAX_CLIENTS', 16))

    def test_a_signal_stops_the_accept_batch(self):
        host = make_host()
        self.listener(host, 5)
        host.gate.on_identify = lambda: host._on_signal(signal.SIGTERM)
        host._accept()
        self.assertEqual(host.gate.identified, 1)

    def test_lines_per_read(self):
        host = make_host()
        a, b = socket.socketpair()
        self.addCleanup(b.close)
        a.setblocking(False)
        client = agy_acp_host.Client(a, agy_acp_host.Peer(600, UID, 0), host._drop_client)
        host.clients.add(client)
        self.addCleanup(host._drop_client, client)
        b.sendall(b''.join(json.dumps({'id': n, 'op': 'snapshot'}).encode() + b'\n' for n in range(40)))
        host._read_client(client)
        self.assertGreaterEqual(client.inbuf.count(b'\n'), 40 - getattr(agy_acp_host, 'CLIENT_LINES', 16))

    def test_a_setting_that_times_out_expires_and_its_id_stays_open(self):
        """Rebuild r2 finding 9: the caller gets "expired". The id stays open (rebuild r3), so agy's late answer is
        attributed and applied as a notification is, never read as an unknown response; MAX_LATE_SETTINGS bounds it."""
        host = make_host()
        host.hold_config = True
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        rid = last_id(host, 'session/set_config_option')
        host.mono.now += host.config_timeout + 1
        host._pump()
        self.assertEqual(reply.code, 'expired')
        self.assertTrue(host.conn.waiting(rid))

    def test_too_many_late_settings_end_the_session(self):
        """Rebuild r3: each late answer keeps an id open; past MAX_LATE_SETTINGS the session ends (fail closed)."""
        with unittest.mock.patch.object(agy_acp_host, 'MAX_LATE_SETTINGS', 2):
            host = make_host()
            host.hold_config = True
            for n in range(3):
                reply = call(host, host.set_config, 'mode', ('plan', 'default')[n % 2], host.tether)
                host.mono.now += host.config_timeout + 1
                host._pump()
                self.assertEqual(reply.code, 'expired')
                self.assertEqual(len(events(host, 'session_ended')), 1 if n == 2 else 0)
            assert_session_ended(self, host)

    def test_poisoned_ids_are_bounded(self):
        with unittest.mock.patch.object(agy_acp_host, 'MAX_POISONED', 3, create=True):
            host = make_host()
            go(host)
            for n, rid in enumerate('abcde'):
                ask(host, rid, toolCallId=f'call-{n}')
                ask(host, rid, toolCallId=f'call-{n}')
            self.assertLessEqual(len(host.poisoned), 3)
            self.assertEqual(host.pending, {})
            ask(host, 'z', toolCallId='call-z')
            self.assertNotIn('z', host.pending)
            end_turn(host)
            go(host)
            ask(host, 'y', toolCallId='call-y')
            self.assertIn('y', host.pending)

    def test_options_keep_only_what_tether_shows(self):
        host = make_host()
        go(host)
        params = copy.deepcopy(PERMISSION['params'])
        for option in params['options']:
            option['extra'] = 'x' * 900
        agy(host, {'jsonrpc': '2.0', 'id': '1', 'method': 'session/request_permission', 'params': params})
        self.assertEqual({key for o in host.pending['1']['options'] for key in o}, {'optionId', 'name', 'kind'})


class ConfigCheckTest(unittest.TestCase):
    """Finding 10: unique ids, the required options, and the configuration known at delivery."""

    def test_incomplete_lists_do_not_replace_the_options(self):
        dup = config_with('mode') + [copy.deepcopy(config_with('mode', currentValue='plan')[2])]
        no_mode = [o for o in config_with('mode') if o['id'] != 'mode']
        for name, options in (('duplicate', dup), ('empty', []), ('no mode', no_mode)):
            with self.subTest(name=name):
                host = make_host()
                before = copy.deepcopy(host.config_options)
                update(host, sessionUpdate='config_option_update', configOptions=options)
                self.assertEqual(host.config_options, before)

    def test_a_setting_answer_with_duplicate_ids(self):
        host = make_host()
        options = config_with('mode', currentValue='plan')
        host.replies['session/set_config_option'] = {'result': {'configOptions': options + [options[0]]}}
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        host.run_until(lambda: reply.done, 5)
        self.assertEqual(reply.code, 'agent_error')

    def test_an_option_known_at_delivery_must_be_in_the_answer(self):
        host = make_host()
        host.pipe.room = 0
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        extra = {'id': 'extra', 'name': 'Extra', 'type': 'select', 'currentValue': 'a',
                 'options': [{'value': 'a', 'name': 'A'}]}
        update(host, sessionUpdate='config_option_update', configOptions=config_with('mode') + [extra])
        host.pipe.room = BIG
        host.run_until(lambda: reply.done, 5)
        self.assertEqual(reply.code, 'agent_error')
        self.assertIn('extra', [o['id'] for o in host.config_options])


class RevokedSubscriberTest(unittest.TestCase):
    """Backlog 11: a subscriber whose peer is refused gets no more output."""

    def subscriber(self, host):
        a, b = socket.socketpair()
        self.addCleanup(b.close)
        a.setblocking(False)
        b.setblocking(False)
        client = agy_acp_host.Client(a, agy_acp_host.Peer(600, UID, 0), host._drop_client)
        client.subscribed = True
        host.clients.add(client)
        self.addCleanup(host._drop_client, client)
        return client, b

    @staticmethod
    def got(sock):
        data = b''
        while True:
            try:
                chunk = sock.recv(1 << 16)
            except (BlockingIOError, OSError):
                return data
            if not chunk:
                return data
            data += chunk

    def test_an_event_waiting_for_a_revoked_subscriber(self):
        host = make_host()
        client, peer = self.subscriber(host)
        host.gate.refused.add(client.peer)
        host.emit({'type': 'probe'})
        host._pump()
        self.assertNotIn(b'probe', self.got(peer))
        self.assertTrue(client.dropped or client.finishing)

    def test_a_refused_client_that_cannot_take_its_last_line_stays_refused(self):
        """A real client whose socket is full: its refusal line cannot go out, so it stays finishing and is not
        dropped. Its peer passes a check again later; its queued answer still never goes out."""
        host = make_host()
        go(host)
        ask(host)
        clear(host)
        client, _peer = self.subscriber(host)
        client.subscribed = False
        while True:  # fill the socket: the peer reads nothing
            try:
                client.sock.send(b'x' * 65536)
            except BlockingIOError:
                break
        host.pipe.room = 0
        reply = answer(host, client=client)
        self.assertFalse(reply.done)
        host.gate.refused.add(client.peer)
        host._pump()
        self.assertEqual((client.refused, client.finishing, client.dropped), (True, True, False))
        host.gate.refused.discard(client.peer)
        host.pipe.room = BIG
        host._pump()
        host._pump()
        self.assertEqual(selected(host), [])
        self.assertFalse(client.dropped)
        self.assertIn('1', host.pending)

    def test_an_event_made_while_writing(self):
        """The answer goes out in the write phase and makes pending_removed for every subscriber."""
        host = make_host()
        go(host)
        ask(host)
        client, peer = self.subscriber(host)
        host._pump()
        self.got(peer)
        host.gate.refused.add(client.peer)
        reply = answer(host)
        self.assertEqual(reply.result, {'answered': True})
        host.mono.now += 1
        host._pump()
        self.assertNotIn(b'pending_removed', self.got(peer))


# rebuild review r2 (round 3) ----------------------------------------------------------------------------------------
class OrderedClients(set):
    """host.clients that the loop reads in the order they were added, so a test can say which request comes first."""

    def __init__(self):
        super().__init__()
        self.order = []

    def add(self, item):
        if item not in self:
            self.order.append(item)
        super().add(item)

    def __iter__(self):
        return iter([item for item in self.order if item in self])


def socket_client(test, host, pid=600):
    """A real Client on a socketpair. Returns (client, the Tether end of the socket)."""
    a, b = socket.socketpair()
    test.addCleanup(b.close)
    a.setblocking(False)
    b.setblocking(False)
    client = agy_acp_host.Client(a, agy_acp_host.Peer(pid, UID, 0), host._drop_client)
    host.clients.add(client)
    test.addCleanup(host._drop_client, client)
    return client, b


def received(sock):
    """The JSON lines that arrived on the Tether end of a socket."""
    data = RevokedSubscriberTest.got(sock)
    return [json.loads(raw) for raw in data.splitlines() if raw.strip()]


def prompt_frame_size(text):
    """The length of the session/prompt frame that a new host writes for this text."""
    probe = make_host()
    go(probe, text)
    return len(probe.pipe.data)


def text_for(size):
    """A prompt text whose session/prompt frame is exactly ``size`` bytes."""
    return 'p' * (100 + size - prompt_frame_size('p' * 100))


def assert_session_ended(test, host, *replies):
    test.assertTrue(host.conn.closed)
    test.assertTrue(host.kills, 'agy was not killed')
    test.assertEqual(len(events(host, 'session_ended')), 1)
    test.assertEqual(host.pending, {})
    test.assertIsNone(host.turn)
    for reply in replies:
        test.assertEqual(reply.code, 'session_ended')


class PartialPromptTest(unittest.TestCase):
    """Rebuild r2 findings 1 and 2: a prompt that has started to go out and loses its authority ends the agy session.
    It never counts as accepted, and agy never gets a whole line."""

    def test_anything_that_stops_a_half_written_prompt_ends_the_session(self):
        for how in ('ctrl-c', 'socket cancel', 'hangup', 'sigterm', 'listener'):
            with self.subTest(how=how):
                host = make_host(pipe=RealPipe(self))
                reply = go(host, 'p' * 8192)
                self.assertTrue(host.conn._queue[0].started)
                extra = []
                if how == 'ctrl-c':
                    host._on_signal(signal.SIGINT)
                elif how == 'socket cancel':
                    extra.append(call(host, host.cancel, 'Tether', host.tether, turn_token=token(host)))
                elif how == 'hangup':
                    host.tether.hung = True
                elif how == 'sigterm':
                    host._on_signal(signal.SIGTERM)
                else:
                    host.gate.refuse = True
                drain(host)
                assert_session_ended(self, host, reply, *extra)
                self.assertNotIn('session/prompt', [f.get('method') for f in frames(host)])
                self.assertEqual(events(host, 'turn_started'), [])
                self.assertNotIn('session/cancel', [f.get('method') for f in frames(host)])

    def test_a_revocation_of_a_sibling_client_ends_a_half_written_prompt(self):
        """The prompt's client never fails a check itself; a sibling client of the same process does. The prompt has
        started, so it cannot be taken back: the session ends."""
        host = make_host(pipe=RealPipe(self))
        first, _first_end = socket_client(self, host)
        second, _second_end = socket_client(self, host)
        reply = call(host, host.prompt, {'session': host.session_id, 'text': 'p' * 8192}, first)
        self.assertTrue(host.conn._queue[0].started)
        while True:  # first's socket is full: it stays refused and finishing, so only "refused" can stop the prompt
            try:
                first.sock.send(b'x' * 65536)
            except BlockingIOError:
                break
        host.gate.refused.add(second.peer)
        self.assertEqual(call(host, host.cancel, 'Tether', second, turn_token=token(host)).code, 'refused')
        self.assertEqual((first.refused, first.dropped), (True, False))
        drain(host)
        assert_session_ended(self, host, reply)
        self.assertNotIn('session/prompt', [f.get('method') for f in frames(host)])

    def test_a_closed_prompt_never_leaves_a_whole_json_value(self):
        """Every byte but the newline, or but the last two: agy must never read a JSON value it could act on at EOF."""
        for size in (4096, 8192):
            for missing in (1, 2):
                with self.subTest(size=size, missing=missing):
                    pipe = RealPipe(self, size)
                    host = make_host(pipe=pipe)
                    reply = go(host, text_for(pipe.size + missing))
                    host.tether.hung = True
                    drain(host)
                    with self.assertRaises(ValueError):
                        json.loads(bytes(host.pipe.data))
                    assert_session_ended(self, host, reply)


class EarlyBytesTest(unittest.TestCase):
    """Rebuild r2 findings 4 and 6: agy output that the host cannot attribute ends the session; it is never applied."""

    def test_an_early_prompt_response_without_its_newline_at_eof(self):
        host = make_host()
        host.pipe.room = 0
        reply = go(host)
        host.conn.feed(line({'jsonrpc': '2.0', 'id': 1, 'result': END_TURN})[:-1])
        host._pump()
        host.pipe.room = BIG
        host._pump()
        host.conn.feed(b'')
        host._pump()
        # rebuild r3: the part of agy's line holds the prompt (it may be the answer that decides the write), so the
        # prompt never goes out; the end of the stream inside a line then ends the session
        assert_session_ended(self, host, reply)
        self.assertEqual(sent(host), [])
        self.assertEqual([e for e in events(host, 'turn_ended') if e['stop_reason'] == 'end_turn'], [])

    def test_a_split_config_response(self):
        host = make_host()
        before = copy.deepcopy(host.config_options)
        host.pipe.room = 0
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        rid = host.conn._queue[-1].rid
        raw = line({'jsonrpc': '2.0', 'id': rid, 'result': {'configOptions': config_with('mode', currentValue='plan')}})
        host.conn.feed(raw[:40])
        host._pump()
        host.pipe.room = BIG
        host._pump()
        host.conn.feed(raw[40:])
        host._pump()
        assert_session_ended(self, host, reply)
        self.assertEqual(host.config_options, before)

    def test_responses_the_host_cannot_attribute(self):
        for case in ('queued', 'partly written', 'already answered', 'unknown int', 'unknown string'):
            with self.subTest(case=case):
                host = make_host(pipe=RealPipe(self)) if case == 'partly written' else make_host()
                replies = []
                if case == 'queued':
                    host.pipe.room = 0
                    replies.append(go(host))
                elif case == 'partly written':
                    replies.append(go(host, 'p' * 8192))
                    self.assertTrue(host.conn._queue[0].started)
                elif case == 'already answered':
                    go(host)
                    end_turn(host)
                rid = {'unknown int': 77, 'unknown string': '1'}.get(case, 1)
                agy(host, {'jsonrpc': '2.0', 'id': rid, 'result': END_TURN})
                drain(host) if case == 'partly written' else host._pump()
                assert_session_ended(self, host, *replies)

    def test_lines_that_are_not_json_rpc(self):
        deep = b'{"jsonrpc":"2.0","id":"1","method":"session/request_permission","params":' \
            + b'[' * 100000 + b']' * 100000 + b'}\n'
        too_deep = []
        for _ in range(acp_jsonrpc.MAX_DEPTH + 5):
            too_deep = [too_deep]
        params = copy.deepcopy(PERMISSION['params'])
        cases = {
            'no method, a pending id': line({'jsonrpc': '2.0', 'id': '1', 'params': params}),
            'past the recursion limit': deep,
            'past MAX_DEPTH': line({'jsonrpc': '2.0', 'id': '1', 'method': 'session/request_permission',
                                    'params': {'a': too_deep}}),
            'a null method': line({'jsonrpc': '2.0', 'id': '1', 'method': None}),
            'not JSON': b'hello\n',
            'a scalar': b'5\n',
            'an array': b'[1, 2]\n',
            'a response with result and error': line({'jsonrpc': '2.0', 'id': 1, 'result': {},
                                                      'error': {'code': 1, 'message': 'x'}}),
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                host = make_host()
                go(host)
                ask(host, '1')
                good = binding(host, '1')
                clear(host)
                host.conn.feed(raw)
                host._pump()
                assert_session_ended(self, host)
                self.assertIn(('1', 'session_ended'), removed(host))
                self.assertEqual(call(host, host.answer, good, host.tether).code, 'session_ended')
                self.assertEqual(selected(host), [])

    def test_blank_lines_are_still_skipped(self):
        host = make_host()
        go(host)
        host.conn.feed(b'\n  \n')
        host._pump()
        self.assertFalse(host.conn.closed)
        self.assertEqual(events(host, 'session_ended'), [])


class TerminalDuplicateTest(unittest.TestCase):
    """Rebuild r2 finding 5: a duplicate request still records that its tool ended."""

    def test_a_duplicate_that_says_its_tool_ended(self):
        for status in ('completed', 'failed'):
            with self.subTest(status=status):
                host = make_host()
                go(host)
                ask(host, '1')
                ask(host, '1', status=status)
                self.assertIn(CALL_ID, host.ended_tools)
                ask(host, '4')
                self.assertNotIn('4', host.pending)
                self.assertEqual(host.pending, {})
                self.assertEqual(selected(host), [])


class CancelNotDeliveredTest(unittest.TestCase):
    """Rebuild r2 findings 7 and 8: a cancel that agy never got never reports cancelled_turn; one shared result
    serves every waiter, the waiters are capped, and a snapshot carries data only."""

    def setUp(self):
        self.host = make_host()
        go(self.host)
        clear(self.host)
        self.host.pipe.room = 0

    def cancel(self, client=None):
        return call(self.host, self.host.cancel, 'Tether', client or self.host.tether, turn_token=token(self.host))

    def test_a_turn_that_ends_before_the_cancel_is_written(self):
        for stop in ('end_turn', 'refusal'):
            with self.subTest(stop=stop):
                self.setUp()
                host = self.host
                first, second = self.cancel(), self.cancel()
                end_turn(host, {'stopReason': stop})
                host.pipe.room = BIG
                host._pump()
                self.assertEqual((first.code, second.code), ('turn_ended', 'turn_ended'))
                self.assertNotIn('session/cancel', [s[1] for s in sent(host)])

    def test_the_waiters_are_capped_and_share_one_result(self):
        host = self.host
        cap = agy_acp_host.MAX_CANCEL_WAITERS
        replies = [self.cancel() for _ in range(cap + 3)]
        self.assertEqual([r.code for r in replies[cap:]], ['busy'] * 3)
        host.pipe.room = BIG
        host._pump()
        results = [r.result for r in replies[:cap]]
        self.assertTrue(all(result == results[0] for result in results))
        self.assertTrue(results[0]['cancelled_turn'])
        self.assertEqual([s[1] for s in sent(host)].count('session/cancel'), 1)

    def test_hello_and_snapshot_during_a_pending_cancel(self):
        host = self.host
        self.cancel()
        json.dumps(host.snapshot())
        self.assertLessEqual(set(host.snapshot()['turn']), {'token', 'started_at', 'sent', 'cancelling'})
        host.snapshot()['turn']['cancelling'] = 'changed by a reader'  # a copy: a reader never changes the turn
        self.assertIs(host.turn['cancelling'], True)
        client, peer = socket_client(self, host)
        peer.sendall(b'{"id": 1, "op": "hello"}\n{"id": 2, "op": "snapshot"}\n')
        for _ in range(3):
            step(host)
        got = received(peer)
        self.assertFalse(client.dropped)
        self.assertEqual([(g['id'], g['ok']) for g in got if 'id' in g], [(1, True), (2, True)])


class DeadlineCheckTest(unittest.TestCase):
    """Rebuild r2 finding 9: a setting past its deadline is an error, whichever comes first: its answer, its timer,
    or a slow peer check."""

    def test_an_answer_that_comes_after_the_deadline(self):
        for value in ('plan', 'default'):
            with self.subTest(value=value):
                host = make_host()
                host.hold_config = True
                reply = call(host, host.set_config, 'mode', value, host.tether)
                rid = last_id(host, 'session/set_config_option')
                host.mono.now += host.config_timeout + 1
                agy(host, {'jsonrpc': '2.0', 'id': rid,
                           'result': {'configOptions': config_with('mode', currentValue=value)}})
                self.assertEqual(reply.code, 'expired')

    def test_an_answer_after_the_deadline_through_a_real_pipe(self):
        """As the review did it: the answer comes on agy's real stdout pipe, so the loop reads it in its read phase,
        before its timers run."""
        for value in ('plan', 'default'):
            with self.subTest(value=value):
                host = make_host()
                out = AgyOut(self, host)
                host.hold_config = True
                reply = call(host, host.set_config, 'mode', value, host.tether)
                rid = last_id(host, 'session/set_config_option')
                host.mono.now += host.config_timeout + 1
                out.write({'jsonrpc': '2.0', 'id': rid,
                           'result': {'configOptions': config_with('mode', currentValue=value)}})
                step(host)
                self.assertEqual(reply.code, 'expired')

    def test_a_late_answer_after_the_timer_is_attributed(self):
        host = make_host()
        host.hold_config = True
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        rid = last_id(host, 'session/set_config_option')
        host.mono.now += host.config_timeout + 1
        host._pump()
        self.assertEqual(reply.code, 'expired')
        agy(host, {'jsonrpc': '2.0', 'id': rid, 'result': {'configOptions': config_with('mode', currentValue='plan')}})
        self.assertEqual(len(reply.calls), 1)
        self.assertFalse(host.conn.closed)
        self.assertEqual(events(host, 'session_ended'), [])
        self.assertEqual(agy_acp_host._current_value(host.config_options, 'mode'), 'plan')

    def test_the_clock_passes_the_deadline_during_the_peer_check(self):
        host = make_host()
        host.pipe.room = 0
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)

        def late():
            host.mono.now += host.config_timeout + 1
        host.gate.during = late
        host.pipe.room = BIG
        host._pump()
        self.assertEqual(reply.code, 'expired')
        self.assertNotIn('session/set_config_option', [s[1] for s in sent(host)])


class PerWriteRevocationTest(unittest.TestCase):
    """Rebuild r2 finding 3: the peer is checked right before each write, and a listener revocation retires every
    operation of that listener, even one whose client passed a check earlier in the same pump."""

    def run_case(self, what):
        host = make_host()
        host.clients = OrderedClients()
        if what == 'answer':
            go(host)
            ask(host)
            clear(host)
        first, first_end = socket_client(self, host)
        second, second_end = socket_client(self, host)
        real = host.gate.verify

        def verify(peer):
            if peer is second.peer:
                host.gate.refuse = True  # the listener moved while the second request was checked
            real(peer)
        host.gate.verify = verify
        request = {'answer': {'op': 'answer', **(binding(host) if what == 'answer' else {})},
                   'prompt': {'op': 'prompt', 'session': host.session_id, 'text': 'hi'},
                   'setting': {'op': 'set_config', 'session': host.session_id, 'config_id': 'mode',
                               'value': 'plan'}}[what]
        first_end.sendall(json.dumps({'id': 1, **request}).encode() + b'\n')
        second_end.sendall(b'{"id": 2, "op": "snapshot"}\n')
        for _ in range(3):
            step(host)
        return host, first, first_end

    def test_each_write_checks_its_peer(self):
        for what, method in (('answer', None), ('prompt', 'session/prompt'), ('setting', 'session/set_config_option')):
            with self.subTest(what=what):
                host, first, first_end = self.run_case(what)
                self.assertEqual(selected(host), [])
                if method:
                    self.assertNotIn(method, [f.get('method') for f in frames(host)])
                self.assertTrue(first.refused)
                self.assertEqual([g.get('ok') for g in received(first_end)], [False])


class CleanupCheckTest(unittest.TestCase):
    """Rebuild r2 backlog 10: output that waits at shutdown goes only to a client whose peer passes a check."""

    def test_a_revoked_subscriber_gets_nothing_at_cleanup(self):
        host = make_host()
        client, peer = socket_client(self, host)
        client.subscribed = True
        host.gate.refused.add(client.peer)
        host.emit({'type': 'probe'})
        host._cleanup()
        self.assertNotIn(b'probe', RevokedSubscriberTest.got(peer))


class WithdrawnOptionTest(unittest.TestCase):
    """Rebuild r2 backlog 11: a model change may withdraw an option; a setting for it is then refused."""

    def test_a_model_change_that_withdraws_thought_level(self):
        host = make_host()
        options = [o for o in config_with('model', currentValue='gemini-4-carbon') if o['id'] != 'thought_level']
        host.replies['session/set_config_option'] = {'result': {'configOptions': options}}
        reply = call(host, host.set_config, 'model', 'gemini-4-carbon', host.tether)
        host.run_until(lambda: reply.done, 5)
        self.assertEqual(reply.result, {'config_options': options})
        self.assertNotIn('thought_level', [o['id'] for o in host.config_options])
        self.assertEqual(call(host, host.set_config, 'thought_level', 'low', host.tether).code, 'invalid')

    def test_only_a_model_change_may_withdraw_an_option(self):
        host = make_host()
        options = [o for o in config_with('mode', currentValue='plan') if o['id'] != 'thought_level']
        host.replies['session/set_config_option'] = {'result': {'configOptions': options}}
        reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        host.run_until(lambda: reply.done, 5)
        self.assertEqual(reply.code, 'agent_error')
        self.assertIn('thought_level', [o['id'] for o in host.config_options])


# rebuild r3 guard proof: tests for guards that no earlier test proved -----------------------------------------------
class SamePidRevocationTest(unittest.TestCase):
    """Rebuild r2 finding 3: a revocation refuses every client of that peer process. A sibling client's queued answer
    is never written, though its own peer still passes a check; it stays refused while its socket is full."""

    def test_a_revocation_refuses_every_client_of_the_process(self):
        host = make_host()
        go(host)
        ask(host)
        clear(host)
        first, _first_end = socket_client(self, host)
        second, _second_end = socket_client(self, host)
        while True:  # first's socket is full: its refusal line cannot go out, so it stays finishing, not dropped
            try:
                first.sock.send(b'x' * 65536)
            except BlockingIOError:
                break
        host.pipe.room = 0
        reply = answer(host, client=first)
        self.assertFalse(reply.done)
        host.gate.refused.add(second.peer)  # only the second socket's peer fails; both are pid 600
        self.assertEqual(call(host, host.cancel, 'Tether', second, turn_token=token(host)).code, 'refused')
        self.assertEqual((first.refused, first.dropped), (True, False))
        host.pipe.room = BIG
        host._pump()
        host._pump()
        self.assertEqual(selected(host), [])
        self.assertIn('1', host.pending)

    def test_a_revocation_retires_a_queued_op_of_the_process_at_once(self):
        """The sibling's answer waits behind another client's frame and the pipe stays full: the revocation ends
        the answer now, with refused, and its frame leaves the queue. The other client's frame stays."""
        host = make_host()
        go(host)
        ask(host)
        clear(host)
        other, _other_end = socket_client(self, host, pid=700)
        first, _first_end = socket_client(self, host)
        second, _second_end = socket_client(self, host)
        host.pipe.room = 0
        config = call(host, host.set_config, 'mode', 'plan', other)
        reply = answer(host, client=first)
        self.assertEqual(len(host.conn._queue), 2)
        host.gate.refused.add(second.peer)
        self.assertEqual(call(host, host.cancel, 'Tether', second, turn_token=token(host)).code, 'refused')
        self.assertEqual(reply.code, 'refused')
        self.assertEqual([frame.owner for frame in host.conn._queue], [other])
        self.assertFalse(config.done)
        host.pipe.room = BIG
        host._pump()
        self.assertEqual(selected(host), [])
        self.assertIn(b'session/set_config_option', bytes(host.pipe.data))


class PartialLineHoldTest(unittest.TestCase):
    """Rebuild r2 finding 4: a part of an agy line holds a Tether write; the rest of the line may decide it."""

    def test_a_part_of_an_agy_line_holds_an_answer(self):
        host = make_host()
        go(host)
        ask(host)
        clear(host)
        host.pipe.room = 0
        reply = answer(host)
        self.assertFalse(reply.done)
        raw = line({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
            'sessionId': host.session_id,
            'update': {'sessionUpdate': 'tool_call_update', 'toolCallId': CALL_ID, 'status': 'completed'}}})
        host.conn.feed(raw[:30])
        host.pipe.room = BIG
        host._pump()
        self.assertEqual(selected(host), [])  # held: the rest of the line is not read yet
        host.conn.feed(raw[30:])
        host._pump()
        self.assertEqual(selected(host), [])  # the tool ended: the answer no longer applies
        self.assertTrue(reply.done)
        self.assertIsNotNone(reply.code)


class CommitSignalTest(unittest.TestCase):
    """Rebuild r2 H1: a write that takes effect at once cannot wait, so a signal that came during its peer check
    refuses it."""

    def test_a_signal_during_the_peer_check_refuses_a_cancel(self):
        host = make_host()
        go(host)
        turn = host.turn
        clear(host)
        host.gate.during = lambda: host._on_signal(signal.SIGTERM)
        self.assertEqual(call(host, host.cancel, 'Tether', host.tether, turn_token=turn['token']).code, 'closing')
        self.assertFalse(turn['cancelling'])
        self.assertNotIn('session/cancel', [f.get('method') for f in frames(host, host.mark)])


class StartCloseTest(unittest.TestCase):
    """Rebuild r2 H9: the start request is checked at write time; a close that comes after session/new was queued
    drops it. The hold does not cover a close (no input waits), so only the check stops it."""

    def test_a_close_after_session_new_was_queued_drops_it(self):
        host = make_host()
        host.session_id = None
        host.pipe.room = 0
        real = host.run_until

        def run_until(done, timeout):
            host.run_until = real
            host._request_shutdown('close')
            host.pipe.room = BIG
            return real(done, timeout)
        host.run_until = run_until
        with self.assertRaises(agy_acp_host.StartError) as caught:
            host._open_session()
        self.assertIn('stopped before the start ended', str(caught.exception))
        host.conn.close()  # the stop after a failed start (_abandon, then _stop_agy) writes what is queued
        for _ in range(3):
            host._pump()
        self.assertNotIn(b'session/new', bytes(host.pipe.data))


class SessionEndTest(unittest.TestCase):
    """The fail-closed rule (rebuild r3)."""

    def test_the_session_end_drops_the_queue_at_once(self):
        """Not after the next flush: nothing queued can be written once the session ended."""
        host = make_host()
        host.pipe.room = 0
        reply = go(host)
        self.assertTrue(host.conn.wants_write)
        host._end_session('probe')
        self.assertTrue(host.conn.closed)
        self.assertFalse(host.conn.wants_write)
        assert_session_ended(self, host, reply)

    def test_a_failed_handler_propagates_to_crash(self):
        """Crash-only rule: an unexpected exception in a request handler propagates (no reply sent)."""
        host = make_host()
        go(host)
        ask(host)
        clear(host)
        with unittest.mock.patch.object(host, '_tool_ended', side_effect=RuntimeError('bug')):
            with self.assertRaises(RuntimeError):
                ask(host, '1', status='completed')
        self.assertEqual([s for s in sent(host) if s[0] == 'respond'], [])


# rebuild review r3 (round 4) ----------------------------------------------------------------------------------------
class BatchTimerExpiryTest(unittest.TestCase):
    """Rebuild r3 finding 1: a timer cancelled by an earlier due timer in the same tick must never run."""

    def test_expiring_ten_or_eleven_settings_together_does_not_crash(self):
        for count in (10, 11):
            with self.subTest(count=count):
                host = make_host()
                host.hold_config = True
                client, peer = socket_client(self, host)
                peer.sendall(b'{"id": 0, "op": "hello"}\n')
                for _ in range(3):
                    step(host)
                received(peer)  # drain hello reply
                for n in range(1, count + 1):
                    val = ('plan', 'default')[n % 2]
                    peer.sendall(json.dumps({
                        'id': n, 'op': 'set_config', 'session': host.session_id,
                        'config_id': 'mode', 'value': val,
                    }).encode() + b'\n')
                for _ in range(4):
                    step(host)
                host.mono.now += host.config_timeout + 1
                step(host)
                host.mono.now += agy_acp_host.CLIENT_VERIFY + 0.01
                step(host)
                got = received(peer)
                replies = {m['id']: m for m in got if 'id' in m}
                ev = [m['event'] for m in got if 'event' in m]
                self.assertEqual(set(replies), set(range(1, count + 1)))
                for n in range(1, agy_acp_host.MAX_LATE_SETTINGS + 2):
                    self.assertEqual(replies[n]['code'], 'expired')
                for n in range(agy_acp_host.MAX_LATE_SETTINGS + 2, count + 1):
                    self.assertEqual(replies[n]['code'], 'session_ended')
                self.assertTrue(any(e.get('type') == 'session_ended' for e in ev))
                assert_session_ended(self, host)

    def test_expiring_nine_written_and_one_queued_setting_together(self):
        host = make_host()
        host.hold_config = True
        replies = [call(host, host.set_config, 'mode', ('plan', 'default')[n % 2], host.tether)
                   for n in range(agy_acp_host.MAX_LATE_SETTINGS + 1)]
        host.pipe.room = 0
        queued = call(host, host.set_config, 'mode', 'plan', host.tether)
        host.mono.now += host.config_timeout + 1
        host._pump()
        self.assertEqual([r.code for r in replies], ['expired'] * (agy_acp_host.MAX_LATE_SETTINGS + 1))
        self.assertEqual(queued.code, 'session_ended')
        assert_session_ended(self, host)

    def test_a_timer_cancelling_another_due_timer_in_the_same_tick(self):
        host = make_host()
        ran = []
        second = None

        def first():
            ran.append('first')
            second[1] = None

        host._after(1.0, first)
        second = host._after(1.0, lambda: ran.append('second'))
        host.mono.now += 2.0
        host._run_timers()
        self.assertEqual(ran, ['first'])
        self.assertIsNone(host._session_ended)
        self.assertFalse(host.conn.closed)


class PartialWriteEofTest(unittest.TestCase):
    """Rebuild r3 finding 2: clean EOF or agy exit while stdin holds a partial frame ends the session."""

    def test_clean_eof_during_a_partial_prompt_ends_the_session(self):
        for size in (4096, 8192):
            with self.subTest(size=size):
                pipe = RealPipe(self, size)
                host = make_host(pipe=pipe)
                out = AgyOut(self, host)
                prompt_reply = go(host, text_for(pipe.size + 2))
                self.assertTrue(host.conn._queue[0].started)
                config_reply = call(host, host.set_config, 'mode', 'plan', host.tether)
                out.close()
                step(host)
                drain(host)
                assert_session_ended(self, host, prompt_reply, config_reply)
                with self.assertRaises(ValueError):
                    json.loads(bytes(host.pipe.data))

    def test_agy_exit_during_a_partial_prompt_ends_the_session(self):
        pipe = RealPipe(self, 4096)
        host = make_host(pipe=pipe)
        prompt_reply = go(host, text_for(pipe.size + 1))
        self.assertTrue(host.conn._queue[0].started)
        config_reply = call(host, host.set_config, 'mode', 'plan', host.tether)
        host._agy_exit_seen()
        drain(host)
        assert_session_ended(self, host, prompt_reply, config_reply)


class MalformedTerminalPermissionTest(unittest.TestCase):
    """Rebuild r3 finding 3: terminal tool status invalidates the tool even when permission options are malformed."""

    def test_malformed_duplicate_with_terminal_status_invalidates_the_tool(self):
        overlong = copy.deepcopy(PERMISSION['params']['options'])
        overlong[0]['name'] = 'x' * (agy_acp_host.MAX_OPTION_TEXT + 1)
        cases = [
            ('completed', []),
            ('failed', []),
            ('completed', overlong),
            ('failed', 'not-a-list'),
        ]
        for status, options in cases:
            with self.subTest(status=status, options=type(options).__name__):
                host = make_host()
                go(host)
                ask(host, '1')
                ask(host, '2')
                good2 = binding(host, '2')
                clear(host)
                params = copy.deepcopy(PERMISSION['params'])
                params['toolCall']['status'] = status
                params['options'] = options
                agy(host, {'jsonrpc': '2.0', 'id': '1', 'method': 'session/request_permission', 'params': params})
                self.assertIn(CALL_ID, host.ended_tools)
                self.assertEqual(host.pending, {})
                self.assertIn(('2', 'tool_ended'), removed(host))
                self.assertEqual(call(host, host.answer, good2, host.tether).code, 'stale')
                self.assertEqual(selected(host), [])

    def test_malformed_non_duplicate_with_terminal_status_invalidates_the_tool(self):
        overlong = copy.deepcopy(PERMISSION['params']['options'])
        overlong[0]['name'] = 'x' * (agy_acp_host.MAX_OPTION_TEXT + 1)
        for status, options in (('completed', []), ('failed', overlong)):
            with self.subTest(status=status):
                host = make_host()
                go(host)
                ask(host, '1')
                good1 = binding(host, '1')
                clear(host)
                params = copy.deepcopy(PERMISSION['params'])
                params['toolCall']['status'] = status
                params['options'] = options
                agy(host, {'jsonrpc': '2.0', 'id': '2', 'method': 'session/request_permission', 'params': params})
                self.assertIn(CALL_ID, host.ended_tools)
                self.assertEqual(host.pending, {})
                self.assertIn(('1', 'tool_ended'), removed(host))
                self.assertEqual(call(host, host.answer, good1, host.tether).code, 'stale')
                self.assertEqual(selected(host), [])


def fire_timeout(client, rid):
    """Run the deadline timer of an open request now, on its own thread as the timer does.

    The request itself gets a deadline that never passes in a test. With a short real one, a busy machine can reach
    the deadline before the first byte is written, and the test then checks another case."""
    timer = client._open[client._wire_key(rid)]['timer']
    threading.Thread(target=timer.function, args=timer.args, daemon=True).start()


class HostClientAndCrashPathTest(unittest.TestCase):
    """Unit tests for HostClient EOF settlement (crash-only rule 2) and Host.run() crash path (rule 1)."""

    def test_host_client_settles_open_ops_once_on_eof_and_preserves_replied_ops(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        events_seen = []
        closed = []
        client = agy_acp_host.HostClient(sock=a, on_event=events_seen.append, on_close=closed.append)
        self.addCleanup(client.close)
        r1 = client.send('snapshot', rid='1')
        r2 = client.send('answer', rid='2')
        r3 = client.send('cancel', rid='3')
        r5 = client.send('prompt', rid='5')
        # Host answers only request 1, then crashes (closes socket without replying to 2, 3 or 5).
        b.sendall(b'{"id":"1","ok":true,"result":{"state":"idle"}}\n')
        self.assertEqual(client.wait(r1), {'id': '1', 'ok': True, 'result': {'state': 'idle'}})
        b.close()
        rep2 = client.wait(r2)
        rep3 = client.wait(r3)
        # A sent answer or prompt settles as outcome_unknown (sent, not confirmed); others settle as session_ended.
        for rid, rep in (('2', rep2), ('5', client.wait(r5))):
            self.assertEqual((rep['id'], rep['ok'], rep['code']), (rid, False, 'outcome_unknown'))
            self.assertEqual((rep.get('sent'), rep.get('confirmed')), (True, False))
        self.assertEqual((rep3['id'], rep3['ok'], rep3['code']), ('3', False, 'session_ended'))
        self.assertTrue(any(e.get('type') == 'session_ended' for e in events_seen))
        self.assertEqual(len(closed), 1)
        # Sending after close (never reached wire) settles immediately as session_ended even for answer and prompt.
        for op in ('answer', 'prompt'):
            rep4 = client.wait(client.send(op, rid='4'))
            self.assertEqual((rep4['id'], rep4['ok'], rep4['code']), ('4', False, 'session_ended'))

    def test_host_client_settles_on_invalid_host_frame(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        client = agy_acp_host.HostClient(sock=a)
        self.addCleanup(client.close)
        rid = client.send('snapshot', rid='bad')
        b.sendall(b'not-json\n')
        rep = client.wait(rid)
        self.assertEqual((rep['id'], rep['ok'], rep['code']), ('bad', False, 'session_ended'))

    def test_host_client_eof_failing_callback_still_settles_remaining_ops(self):
        """r1 finding 9: a raising EOF callback must never strand subsequent ops."""
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        client = agy_acp_host.HostClient(sock=a)
        self.addCleanup(client.close)
        got1, got2 = [], []
        done2 = threading.Event()

        def boom_cb(reply):
            got1.append(reply)
            raise RuntimeError('injected callback failure on EOF')

        def ok_cb(reply):
            got2.append(reply)
            done2.set()

        client.send('snapshot', rid='op1', on_reply=boom_cb)
        client.send('answer', rid='op2', on_reply=ok_cb)
        b.close()
        self.assertTrue(done2.wait(), 'second op was stranded by first callback failure')
        self.assertEqual(len(got1), 1)
        self.assertEqual(got1[0]['code'], 'session_ended')
        self.assertEqual(len(got2), 1)
        self.assertEqual(got2[0]['code'], 'outcome_unknown')
        self.assertEqual(client._open, {})

    def test_host_client_rejects_colliding_ids_and_field_id_overwrite(self):
        """r1 finding 10: auto IDs must never collide with explicit caller IDs; duplicate IDs and id/op fields raise."""
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        client = agy_acp_host.HostClient(sock=a)
        self.addCleanup(client.close)
        got_ans, got_snap = [], []
        ev_ans, ev_snap = threading.Event(), threading.Event()
        rid1 = client.send('answer', rid='hc1', on_reply=lambda r: (got_ans.append(r), ev_ans.set()))
        rid2 = client.send('snapshot', on_reply=lambda r: (got_snap.append(r), ev_snap.set()))
        self.assertEqual(rid1, 'hc1')
        self.assertNotEqual(rid2, 'hc1')
        with self.assertRaises(ValueError):
            client.send('snapshot', rid='hc1')
        with self.assertRaises(ValueError):
            client.send('snapshot', id='req')
        with self.assertRaises((ValueError, TypeError)):
            client.send('snapshot', op='evil')
        b.sendall(json.dumps({'id': rid1, 'ok': True, 'result': {'answered': True}}).encode() + b'\n')
        b.sendall(json.dumps({'id': rid2, 'ok': True, 'result': {'state': 'idle'}}).encode() + b'\n')
        self.assertTrue(ev_ans.wait())
        self.assertTrue(ev_snap.wait())
        self.assertEqual(got_ans[0]['result'], {'answered': True})
        self.assertEqual(got_snap[0]['result'], {'state': 'idle'})

    def test_host_client_concurrent_send_failure_preserves_buffered_success(self):
        """r1 finding 11: a send failure on a peer-closed socket must not discard an already buffered success reply."""
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        paused = threading.Event()
        release = threading.Event()

        def on_event(ev):
            if ev.get('type') == 'pause':
                paused.set()
                release.wait()

        client = agy_acp_host.HostClient(sock=a, on_event=on_event)
        self.addCleanup(client.close)
        got_ans, got_snap = [], []
        ev_ans, ev_snap = threading.Event(), threading.Event()
        client.send('answer', rid='ans1', on_reply=lambda r: (got_ans.append(r), ev_ans.set()))
        b.sendall(b'{"seq":1,"event":{"type":"pause"}}\n')
        self.assertTrue(paused.wait())
        # Peer delivers a complete success reply for ans1 and then closes its socket.
        b.sendall(b'{"id":"ans1","ok":true,"result":{"answered":true}}\n')
        b.close()
        # Concurrent send hits BrokenPipeError while reader is paused before reading ans1's buffered reply.
        client.send('snapshot', rid='snap1', on_reply=lambda r: (got_snap.append(r), ev_snap.set()))
        release.set()
        self.assertTrue(ev_ans.wait())
        self.assertTrue(ev_snap.wait())
        self.assertEqual(got_ans, [{'id': 'ans1', 'ok': True, 'result': {'answered': True}}])
        self.assertEqual(len(got_snap), 1)
        self.assertEqual((got_snap[0]['ok'], got_snap[0]['code']), (False, 'session_ended'))

    def test_host_client_deadlines_bound_send_wait_and_callback_ops(self):
        """r1 finding 12: hung host must bound large send(), small call()/wait(), and callback-based send()."""
        with self.subTest(case='large_send_timeout'):
            a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(a.close)
            self.addCleanup(b.close)
            a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            b.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            client = agy_acp_host.HostClient(sock=a)
            self.addCleanup(client.close)
            rep = client.call('prompt', timeout=0.05, text='x' * 500_000)
            self.assertEqual((rep['ok'], rep['code']), (False, 'session_ended'))
            self.assertIn('timed out', rep['error'])
            self.assertEqual(client._open, {})
            self.assertEqual(client._await, {})

        with self.subTest(case='small_call_timeout'):
            a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(a.close)
            self.addCleanup(b.close)
            client = agy_acp_host.HostClient(sock=a)
            self.addCleanup(client.close)
            rep = client.call('snapshot', timeout=0.05)
            self.assertEqual((rep['ok'], rep['code']), (False, 'session_ended'))
            self.assertIn('timed out', rep['error'])
            self.assertEqual(client._open, {})
            self.assertEqual(client._await, {})

        with self.subTest(case='unsent_answer_send_timeout_is_session_ended'):
            a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(a.close)
            self.addCleanup(b.close)
            a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            b.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            client = agy_acp_host.HostClient(sock=a)
            self.addCleanup(client.close)
            # Large answer line cannot finish writing before timeout -> provably never reached host -> session_ended.
            rep = client.call('answer', timeout=0.05, tool_call_id='x' * 500_000)
            self.assertEqual((rep['ok'], rep['code']), (False, 'session_ended'))
            self.assertIn('timed out', rep['error'])
            self.assertEqual(client._open, {})
            self.assertEqual(client._await, {})

        with self.subTest(case='callback_op_timeout'):
            a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(a.close)
            self.addCleanup(b.close)
            client = agy_acp_host.HostClient(sock=a)
            self.addCleanup(client.close)
            got = []
            done = threading.Event()
            client.send('snapshot', rid='cb1', timeout=0.05, on_reply=lambda r: (got.append(r), done.set()))
            self.assertTrue(done.wait(), 'callback op had no deadline')
            self.assertEqual((got[0]['ok'], got[0]['code']), (False, 'session_ended'))
            self.assertEqual(client._open, {})

    def test_host_client_serialization_error_registers_nothing(self):
        """r1 finding 13: JSON serialization failure must not register an unsent op."""
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        closed = threading.Event()
        client = agy_acp_host.HostClient(sock=a, on_close=lambda _r: closed.set())
        self.addCleanup(client.close)
        got = []
        with self.assertRaises(ValueError):
            client.send('set_config', value=float('nan'), on_reply=got.append)
        self.assertEqual(client._open, {})
        self.assertEqual(client._await, {})
        b.close()
        self.assertTrue(closed.wait())
        self.assertEqual(got, [])

    def test_r2_5_host_client_rejects_wire_colliding_surrogate_ids(self):
        """r2 #5: IDs that do not round-trip identically through JSON wire encoding (e.g. surrogate pairs) are rejected."""
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        client = agy_acp_host.HostClient(sock=a)
        self.addCleanup(client.close)
        with self.assertRaises(ValueError):
            client.send('answer', rid='\ud83d\ude00')
        self.assertEqual(client._open, {})
        got = []
        ev = threading.Event()
        rid = client.send('snapshot', rid='\U0001f600', on_reply=lambda r: (got.append(r), ev.set()))
        with self.assertRaises(ValueError):
            client.send('snapshot', rid='\U0001f600')
        b.sendall(json.dumps({'id': rid, 'ok': True, 'result': {'state': 'idle'}}).encode() + b'\n')
        self.assertTrue(ev.wait())
        self.assertEqual(got[0]['result'], {'state': 'idle'})

    def test_r2_7_host_client_timer_start_failure_and_cancel_interrupt(self):
        """r2 #7: Timer.start failure registers nothing; KeyboardInterrupt in timer.cancel() never strands settlement."""
        with self.subTest(case='timer_start_failure'):
            a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(a.close)
            self.addCleanup(b.close)
            client = agy_acp_host.HostClient(sock=a)
            self.addCleanup(client.close)
            got = []
            with unittest.mock.patch.object(threading.Timer, 'start', side_effect=RuntimeError('no threads')):
                with self.assertRaises(RuntimeError):
                    client.send('snapshot', rid='t1', timeout=0.2, on_reply=got.append)
            self.assertEqual(client._open, {})
            self.assertEqual(client._await, {})
            client.close()
            self.assertEqual(got, [])

        with self.subTest(case='timer_cancel_keyboard_interrupt'):
            a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(a.close)
            self.addCleanup(b.close)
            client = agy_acp_host.HostClient(sock=a)
            self.addCleanup(client.close)
            got1, got2 = [], []
            ev1, ev2 = threading.Event(), threading.Event()
            client.send('snapshot', rid='k1', timeout=600, on_reply=lambda r: (got1.append(r), ev1.set()))
            client.send('snapshot', rid='k2', timeout=600, on_reply=lambda r: (got2.append(r), ev2.set()))
            first_entry = next(iter(client._open.values()))
            first_entry['timer'].cancel = lambda: (_ for _ in ()).throw(KeyboardInterrupt('injected cancel interrupt'))
            b.close()
            self.assertTrue(ev1.wait(), 'op1 stranded after timer.cancel KeyboardInterrupt')
            self.assertTrue(ev2.wait(), 'op2 stranded after timer.cancel KeyboardInterrupt')
            self.assertEqual(got1[0]['code'], 'session_ended')
            self.assertEqual(got2[0]['code'], 'session_ended')
            self.assertEqual(client._open, {})

    def test_r2_8_host_client_stale_timer_cannot_close_reused_id_or_unrelated_op(self):
        """r2 #8: timers capture unique internal op tokens, so a delayed old timer never closes a reused ID or other op."""
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        client = agy_acp_host.HostClient(sock=a)
        self.addCleanup(client.close)
        hit = threading.Event()
        release = threading.Event()
        done = threading.Event()
        real_timeout = client._on_timeout
        captured = []

        def pause_first(*args):
            first = not captured
            if first:
                captured.append(args)
                hit.set()
                release.wait()
            try:
                return real_timeout(*args)
            finally:
                if first:
                    done.set()

        client._on_timeout = pause_first
        got1, got2, got3 = [], [], []
        ev1, ev2, ev3 = threading.Event(), threading.Event(), threading.Event()
        client.send('snapshot', rid='reused', timeout=600, on_reply=lambda r: (got1.append(r), ev1.set()))
        fire_timeout(client, 'reused')
        self.assertTrue(hit.wait(), 'first timer never fired')
        # Complete op1 successfully while its timeout callback is paused.
        b.sendall(b'{"id":"reused","ok":true,"result":{"first":true}}\n')
        self.assertTrue(ev1.wait())
        self.assertEqual(got1[0]['result'], {'first': True})
        # Reuse the same ID for an answer, plus another unrelated op.
        client.send('answer', rid='reused', timeout=600, on_reply=lambda r: (got2.append(r), ev2.set()))
        client.send('snapshot', rid='other', timeout=600, on_reply=lambda r: (got3.append(r), ev3.set()))
        # Release the stale timer callback and wait for it to finish; it must NOT close op2 or op3.
        release.set()
        self.assertTrue(done.wait(), 'stale timer callback did not finish')
        self.assertFalse(ev2.is_set(), f'stale timer killed reused ID: {got2}')
        self.assertFalse(ev3.is_set(), f'stale timer killed unrelated op: {got3}')
        b.sendall(b'{"id":"reused","ok":true,"result":{"answered":true}}\n')
        b.sendall(b'{"id":"other","ok":true,"result":{"state":"idle"}}\n')
        self.assertTrue(ev2.wait())
        self.assertTrue(ev3.wait())
        self.assertEqual(got2[0]['result'], {'answered': True})
        self.assertEqual(got3[0]['result'], {'state': 'idle'})

    def test_r3_1_complete_answer_with_post_send_interrupt_is_outcome_unknown(self):
        """r3 new #1: a complete answer accepted by the kernel must settle as outcome_unknown even if KeyboardInterrupt follows."""
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)

        class InterruptAfterSendSock:
            def __init__(self, inner):
                self._inner = inner

            def send(self, data, flags=0):
                n = self._inner.send(data, flags)
                raise KeyboardInterrupt('post-send interrupt')

            def __getattr__(self, name):
                return getattr(self._inner, name)

        client = agy_acp_host.HostClient(sock=InterruptAfterSendSock(a))
        self.addCleanup(client.close)
        got, ev = [], threading.Event()
        with self.assertRaises(KeyboardInterrupt):
            client.send('answer', rid='a', timeout=600, on_reply=lambda r: (got.append(r), ev.set()))
        received = b.recv(4096)
        self.assertEqual(received, b'{"id":"a","op":"answer"}\n')
        self.assertTrue(ev.wait(), 'answer callback never settled')
        self.assertEqual(got[0]['code'], 'outcome_unknown', f'complete answer reported as failed: {got[0]}')
        self.assertTrue(got[0].get('sent'))
        self.assertFalse(got[0].get('confirmed'))

    def test_r3_1_partial_answer_timeout_is_session_ended(self):
        """r3 new #2: a partial answer (no newline sent) that times out must settle as session_ended, never outcome_unknown."""
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        timer_entered = threading.Event()

        class PartialSendSock:
            def __init__(self, inner):
                self._inner = inner
                self._calls = 0

            def send(self, data, flags=0):
                self._calls += 1
                if self._calls == 1:
                    n = self._inner.send(bytes(data[:1]), flags)
                    fire_timeout(client, 'p1')
                    timer_entered.wait()  # hold the send until the deadline timer runs
                    return n
                raise BlockingIOError('socket full after partial byte')

            def __getattr__(self, name):
                return getattr(self._inner, name)

        client = agy_acp_host.HostClient(sock=PartialSendSock(a))
        self.addCleanup(client.close)
        real_on_timeout = client._on_timeout

        def track_timeout(*args, **kwargs):
            timer_entered.set()
            return real_on_timeout(*args, **kwargs)

        client._on_timeout = track_timeout
        got, ev = [], threading.Event()
        client.send('answer', rid='p1', timeout=600, on_reply=lambda r: (got.append(r), ev.set()))
        self.assertTrue(ev.wait(), 'partial answer never settled')
        self.assertEqual(b.recv(4096), b'{')
        self.assertEqual(got[0]['code'], 'session_ended', f'partial answer reported as sent: {got[0]}')
        self.assertIn('timed out', got[0]['error'])

    def test_an_answer_whose_deadline_passes_before_the_first_byte_is_session_ended(self):
        """B1814: a busy machine can reach the deadline before the first write. Nothing was sent, and the reply says so."""
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        client = agy_acp_host.HostClient(sock=a)
        self.addCleanup(client.close)
        got = []
        # The clock is read once for the deadline and once before the first write.
        clock = unittest.mock.Mock(monotonic=unittest.mock.Mock(side_effect=[0, 600]))
        with unittest.mock.patch.object(agy_acp_host, 'time', clock):
            client.send('answer', rid='late', timeout=600, on_reply=got.append)
        b.setblocking(False)  # the socket is closed by now; one left open fails here and does not hang
        self.assertEqual(b.recv(4096), b'')
        self.assertEqual([(r['ok'], r['code']) for r in got], [(False, 'session_ended')])
        self.assertIn('timed out', got[0]['error'])

    def test_r3_1_stale_timer_cannot_close_between_token_check_and_close(self):
        """r3 r2 #8: token check and connection close happen under the same lock; pausing before _fail_all cannot close a reused op."""
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        client = agy_acp_host.HostClient(sock=a)
        self.addCleanup(client.close)
        entered_fail = threading.Event()
        release_fail = threading.Event()
        fail_done = threading.Event()
        real_fail_all = client._fail_all
        real_close_sock = client._close_sock
        close_lock_states = []
        paused = {'done': False}

        def wrapped_close_sock():
            close_lock_states.append(client._lock.locked())
            return real_close_sock()

        def pause_timeout_fail(reason, *args, **kwargs):
            is_first = reason == 'request timed out' and not paused['done']
            if is_first:
                paused['done'] = True
                entered_fail.set()
                release_fail.wait()
            try:
                return real_fail_all(reason, *args, **kwargs)
            finally:
                if is_first:
                    fail_done.set()

        client._close_sock = wrapped_close_sock
        client._fail_all = pause_timeout_fail
        got1, got2, got3 = [], [], []
        ev1, ev2, ev3 = threading.Event(), threading.Event(), threading.Event()
        client.send('snapshot', rid='reused', timeout=600, on_reply=lambda r: (got1.append(r), ev1.set()))
        fire_timeout(client, 'reused')
        self.assertTrue(entered_fail.wait(), 'timeout never reached _fail_all')
        # Complete op1, reuse its ID for op2, and send unrelated op3 while the stale timer is paused at _fail_all.
        b.sendall(b'{"id":"reused","ok":true,"result":{"first":true}}\n')
        self.assertTrue(ev1.wait())
        self.assertEqual(got1[0]['result'], {'first': True})
        client.send('answer', rid='reused', timeout=600, on_reply=lambda r: (got2.append(r), ev2.set()))
        client.send('snapshot', rid='other', timeout=600, on_reply=lambda r: (got3.append(r), ev3.set()))
        release_fail.set()
        self.assertTrue(fail_done.wait(), 'stale timer _fail_all did not finish')
        self.assertFalse(ev2.is_set(), f'stale timer closed reused op: {got2}')
        self.assertFalse(ev3.is_set(), f'stale timer closed unrelated op: {got3}')
        self.assertEqual(close_lock_states, [], 'stale timer closed socket')
        b.sendall(b'{"id":"reused","ok":true,"result":{"answered":true}}\n')
        b.sendall(b'{"id":"other","ok":true,"result":{"state":"idle"}}\n')
        self.assertTrue(ev2.wait())
        self.assertTrue(ev3.wait())
        self.assertEqual(got2[0]['result'], {'answered': True})
        self.assertEqual(got3[0]['result'], {'state': 'idle'})
        # Also verify a legitimate close always invokes _close_sock while holding _lock.
        client.close()
        self.assertTrue(close_lock_states and all(close_lock_states), f'_close_sock ran unlocked: {close_lock_states}')

    def test_r2_4_peer_pidfd_falls_back_only_on_unsupported_errnos(self):
        """r2 #4: peer_pidfd returns None only on unsupported-feature errnos; EIO propagates."""
        import errno
        class FakeSock:
            def __init__(self, err):
                self.err = err
            def getsockopt(self, level, opt):
                raise OSError(self.err, 'mocked')

        for code in (errno.ENOPROTOOPT, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL):
            self.assertIsNone(agy_acp_host.peer_pidfd(FakeSock(code)))
        with self.assertRaises(OSError):
            agy_acp_host.peer_pidfd(FakeSock(errno.EIO))

    def test_r2_9_emergency_kill_and_reap_serialize_on_reap_lock(self):
        """r2 #9: emergency _kill_agy_now() holds _reap_lock across its waitid check and os.killpg."""
        host = make_host()
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()) if proc.poll() is None else None)
        host.agy = proc
        host._agy_pid = proc.pid
        entered_waitid = threading.Event()
        release_kill = threading.Event()
        self.addCleanup(release_kill.set)  # a failed check must not leave the thread, and this process, waiting
        reap_finished = threading.Event()
        killpg_saw_echild = []
        real_waitid = os.waitid
        real_killpg = os.killpg

        def paused_waitid(idtype, pid, opts):
            res = real_waitid(idtype, pid, opts)
            if pid == proc.pid:
                entered_waitid.set()
                release_kill.wait()
            return res

        def checked_killpg(pgid, sig):
            try:
                real_waitid(os.P_PID, pgid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                killpg_saw_echild.append(True)
            return real_killpg(pgid, sig)

        with unittest.mock.patch('os.waitid', side_effect=paused_waitid), \
             unittest.mock.patch('os.killpg', side_effect=checked_killpg):
            t_watch = threading.Thread(target=host._kill_agy_now)
            t_watch.start()
            self.assertTrue(entered_waitid.wait())
            # While watchdog is between waitid() and killpg(), terminate proc and try to reap under _reap_lock.
            real_killpg(proc.pid, signal.SIGKILL)
            def do_reap():
                with host._reap_lock:
                    proc.wait()
                    host._agy_reaped = True
                reap_finished.set()
            t_reap = threading.Thread(target=do_reap)
            t_reap.start()
            # Because _kill_agy_now holds _reap_lock, do_reap MUST block until watchdog completes killpg.
            self.assertFalse(reap_finished.wait(0.1), 'main thread reaped agy while watchdog held emergency kill')
            release_kill.set()
            t_watch.join()
            t_reap.join()
        self.assertTrue(reap_finished.is_set())
        self.assertEqual(killpg_saw_echild, [], 'emergency killpg ran after PID was already reaped')

    def test_host_run_crashes_kills_agy_and_exits_3_on_unexpected_exception(self):
        for exc_cls in (RuntimeError, SystemExit, KeyboardInterrupt):
            with self.subTest(exc=exc_cls.__name__):
                exits = []
                kills = []
                host = make_host(exit_fn=exits.append)
                host.start = lambda: None
                host._kill_agy_now = lambda: kills.append(True)
                host._step = lambda _timeout, c=exc_cls: (_ for _ in ()).throw(c('boom'))
                code = host.run()
                self.assertEqual(code, 3)
                self.assertEqual(kills, [True])
                self.assertEqual(exits, [3])


class SlowVerifyWriteDeadlineTest(unittest.TestCase):
    """Rebuild r3 finding 5: a slow peer verification past WRITE_TIMEOUT must not deliver or write another pipeful."""

    def test_slow_verification_crossing_write_deadline_blocks_allow_and_setting(self):
        for what in ('answer', 'set_config'):
            with self.subTest(what=what):
                pipe = RealPipe(self, 4096)
                host = make_host(pipe=pipe)
                if what == 'answer':
                    go(host)
                    pipe.read()
                    ask(host)
                    clear(host)
                pipe.fill(leave=50)
                if what == 'answer':
                    reply = answer(host)
                else:
                    reply = call(host, host.set_config, 'mode', 'plan', host.tether)
                self.assertFalse(reply.done)
                host.mono.now += acp_jsonrpc.WRITE_TIMEOUT - 0.01
                pipe.read()
                host.gate.during = lambda: setattr(host.mono, 'now', host.mono.now + 0.1)
                host._pump()
                pipe.read()
                self.assertEqual(reply.code, 'gone')
                self.assertTrue(host.conn.closed)
                self.assertEqual(selected(host), [])
                self.assertNotIn('session/set_config_option', [f.get('method') for f in frames(host)])

    def test_slow_verification_crossing_write_deadline_stops_partial_prompt(self):
        pipe = RealPipe(self, 4096)
        host = make_host(pipe=pipe)
        reply = go(host, 'p' * 12000)
        self.assertTrue(host.conn._queue[0].started)
        sent_before = host.conn._queue[0].sent
        self.assertGreater(sent_before, 0)
        host.mono.now += acp_jsonrpc.WRITE_TIMEOUT - 0.01
        pipe.read()
        self.assertEqual(len(pipe.data), sent_before)
        # tick() runs keep() first, then flush() runs keep() again right before write(): advance the clock on the
        # flush check (the second verify in this pump) so flush itself crosses the 10 s deadline
        calls = {'n': 0}
        real_verify = host.gate.verify

        def slow_on_flush(peer):
            calls['n'] += 1
            if calls['n'] == 2:
                host.mono.now += 0.1
            return real_verify(peer)

        host.gate.verify = slow_on_flush
        host._pump()
        pipe.read()
        self.assertEqual(len(pipe.data), sent_before)
        assert_session_ended(self, host, reply)


class StrictJsonHostTest(unittest.TestCase):
    """Rebuild r3 finding 6: duplicate JSON keys and NaN/Infinity end the session and retire pending approvals."""

    def test_duplicate_id_keys_end_the_session_and_block_allow(self):
        for rid, second in (('1', '2'), ('alpha', 'beta')):
            with self.subTest(rid=rid):
                host = make_host()
                go(host)
                ask(host, rid)
                good = binding(host, rid)
                clear(host)
                raw = (f'{{"jsonrpc":"2.0","id":"{rid}","id":"{second}",'
                       f'"method":"session/request_permission","params":{{}}}}\n').encode()
                host.conn.feed(raw)
                host._pump()
                assert_session_ended(self, host)
                self.assertIn((rid, 'session_ended'), removed(host))
                self.assertEqual(call(host, host.answer, good, host.tether).code, 'session_ended')
                self.assertEqual(selected(host), [])

    def test_nan_and_infinity_end_the_session_and_block_allow(self):
        for token_word in ('NaN', 'Infinity', '-Infinity'):
            with self.subTest(token=token_word):
                host = make_host()
                go(host)
                ask(host, '1')
                good = binding(host, '1')
                clear(host)
                raw = (f'{{"jsonrpc":"2.0","method":"session/update",'
                       f'"params":{{"sessionId":"{host.session_id}","update":{{"x":{token_word}}}}}}}\n').encode()
                host.conn.feed(raw)
                host._pump()
                assert_session_ended(self, host)
                self.assertEqual(call(host, host.answer, good, host.tether).code, 'session_ended')
                self.assertEqual(selected(host), [])


class UnwrittenCancelTurnEndTest(unittest.TestCase):
    """Rebuild r3 finding 7: an unwritten cancel settles as turn_ended immediately when its turn ends."""

    def test_unwritten_cancel_behind_blocked_setting_settles_on_turn_end(self):
        for stop in ('end_turn', 'refusal'):
            with self.subTest(stop=stop):
                host = make_host()
                go(host)
                clear(host)
                host.pipe.room = 0
                setting = call(host, host.set_config, 'mode', 'plan', host.tether)
                t = token(host)
                first = call(host, host.cancel, 'Tether', host.tether, turn_token=t)
                second = call(host, host.cancel, 'Tether', host.tether, turn_token=t)
                self.assertFalse(first.done)
                end_turn(host, {'stopReason': stop})
                # settled immediately at turn end while the pipe is still full and the setting still blocked
                self.assertEqual((first.code, second.code), ('turn_ended', 'turn_ended'))
                self.assertFalse(setting.done)
                # even when the blocked setting later hits WRITE_TIMEOUT, the cancels already settled once
                host.mono.now += acp_jsonrpc.WRITE_TIMEOUT + 1
                host._pump()
                self.assertEqual(setting.code, 'gone')
                self.assertEqual((len(first.calls), len(second.calls)), (1, 1))
                self.assertNotIn('session/cancel', [s[1] for s in sent(host)])

    def test_unwritten_cancel_settles_when_queued_prompt_is_dropped(self):
        host = make_host()
        other, _other_end = socket_client(self, host, pid=701)
        caller, _caller_end = socket_client(self, host, pid=702)
        host.pipe.room = 0
        call(host, host.set_config, 'mode', 'plan', other)
        prompt_reply = call(host, host.prompt, {'session': host.session_id, 'text': 'hi'}, caller)
        cancel_reply = call(host, host.cancel, 'Tether', other, turn_token=token(host))
        self.assertFalse(cancel_reply.done)
        host.gate.refused.add(caller.peer)
        host._revoke(caller)
        self.assertEqual(prompt_reply.code, 'refused')
        self.assertEqual(cancel_reply.code, 'turn_ended')


class CleanupRetryRevocationTest(unittest.TestCase):
    """Rebuild r3 backlog 8: cleanup retries must re-check the peer before flushing buffered events."""

    def test_cleanup_retry_after_revocation_delivers_nothing(self):
        for kind in ('update', 'pending_added'):
            with self.subTest(kind=kind):
                host = make_host()
                if kind == 'pending_added':
                    go(host)
                client, peer = socket_client(self, host)
                client.subscribed = True
                while True:
                    try:
                        client.sock.send(b'x' * 65536)
                    except BlockingIOError:
                        break
                if kind == 'update':
                    update(host, sessionUpdate='agent_message_chunk', content={'type': 'text', 'text': 'secret-u'})
                    needle = b'secret-u'
                else:
                    ask(host, '1')
                    needle = b'pending_added'
                self.assertTrue(client.outbuf)
                # start cleanup: first peer check passes while the socket is full
                step_count = {'n': 0}
                real_step = host._step

                def scripted_step(timeout):
                    real_step(timeout)
                    step_count['n'] += 1
                    if step_count['n'] == 1:
                        # after initial cleanup flush failed on full socket, revoke peer and restore capacity
                        host.gate.refused.add(client.peer)
                        RevokedSubscriberTest.got(peer)

                host._step = scripted_step
                host._cleanup()
                self.assertNotIn(needle, RevokedSubscriberTest.got(peer))


class ExpiredSettingMessageTest(unittest.TestCase):
    """Rebuild r3 backlog 9: distinguish expiry before delivery from expiry while awaiting agy's answer."""

    def test_expired_setting_distinguishes_unsent_from_awaiting_answer(self):
        for value in ('plan', 'default'):
            with self.subTest(value=value, case='timer_then_late_answer'):
                host = make_host()
                host.hold_config = True
                reply = call(host, host.set_config, 'mode', value, host.tether)
                rid = last_id(host, 'session/set_config_option')
                host.mono.now += host.config_timeout + 1
                host._pump()
                self.assertEqual(reply.code, 'expired')
                self.assertNotIn('did not send it', reply.calls[0][1].message)
                self.assertIn('did not answer', reply.calls[0][1].message)
                agy(host, {'jsonrpc': '2.0', 'id': rid,
                           'result': {'configOptions': config_with('mode', currentValue=value)}})
                self.assertEqual(agy_acp_host._current_value(host.config_options, 'mode'), value)

            with self.subTest(value=value, case='late_answer_before_timer'):
                host = make_host()
                host.hold_config = True
                reply = call(host, host.set_config, 'mode', value, host.tether)
                rid = last_id(host, 'session/set_config_option')
                host.mono.now += host.config_timeout + 1
                agy(host, {'jsonrpc': '2.0', 'id': rid,
                           'result': {'configOptions': config_with('mode', currentValue=value)}})
                self.assertEqual(reply.code, 'expired')
                self.assertNotIn('did not send it', reply.calls[0][1].message)
                self.assertIn('did not answer', reply.calls[0][1].message)

            with self.subTest(value=value, case='expired_before_delivery'):
                host = make_host()
                host.pipe.room = 0
                reply = call(host, host.set_config, 'mode', value, host.tether)
                host.gate.during = lambda: setattr(host.mono, 'now', host.mono.now + host.config_timeout + 1)
                host.pipe.room = BIG
                host._pump()
                self.assertEqual(reply.code, 'expired')
                self.assertIn('did not send it', reply.calls[0][1].message)

            with self.subTest(value=value, case='expired_before_delivery_by_timer'):
                host = make_host()
                host.config_timeout = 5.0
                host.pipe.room = 0
                reply = call(host, host.set_config, 'mode', value, host.tether)
                host.mono.now += 6.0
                host._pump()
                self.assertEqual(reply.code, 'expired')
                self.assertIn('did not send it', reply.calls[0][1].message)
                self.assertFalse(host.conn.wants_write)


# rebuild review r4 (round 5) — input/protocol invariants kept; internal fault cases moved to CrashOnlyTest ---------
class CancelRevocationTest(unittest.TestCase):
    """Rebuild r4 finding 1: cancellation invalidates all approvals before publishing events, and answer rejects a
    cancelling turn. (Internal emit failure crash behavior is tested in CrashOnlyTest.)"""

    def test_retire_clears_all_pending_before_publishing_events(self):
        host = make_host()
        go(host)
        for n in range(1, 4):
            ask(host, str(n), toolCallId=f'call-{n}')
        clear(host)
        seen_pending = []
        real_emit = host.emit

        def failing_emit(event):
            if event.get('type') == 'pending_removed':
                seen_pending.append(dict(host.pending))
                raise RuntimeError('injected pending_removed failure')
            return real_emit(event)

        host.emit = failing_emit
        with self.assertRaises(RuntimeError):
            host._retire(list(host.pending.values()), 'cancelled')
        self.assertEqual(seen_pending, [{}])
        self.assertEqual(host.pending, {})
        host._pump()
        cancelled = [s[1] for s in sent(host) if s[0] == 'respond' and s[2] == CANCELLED]
        self.assertEqual(cancelled, ['1', '2', '3'])

    def test_answer_rejects_a_cancelling_turn_at_submit_and_at_write(self):
        with self.subTest(when='at_write'):
            host = make_host()
            go(host)
            ask(host, '1')
            clear(host)
            host.pipe.room = 0
            reply = answer(host, '1')
            self.assertFalse(reply.done)
            host.turn['cancelling'] = True
            host.pipe.room = BIG
            host._pump()
            self.assertEqual(reply.code, 'stale')
            self.assertEqual(selected(host), [])

        with self.subTest(when='at_submit'):
            host = make_host()
            go(host)
            ask(host, '1')
            clear(host)
            host.turn['cancelling'] = True
            with self.assertRaises(agy_acp_host.OpError) as caught:
                host.answer(binding(host, '1'), host.tether, lambda *_args: None)
            self.assertEqual(caught.exception.code, 'stale')
            self.assertFalse(host.conn.wants_write)
            self.assertEqual(selected(host), [])


class MismatchedFrameShapeTest(unittest.TestCase):
    """Rebuild r4 finding 2: ACP method and frame type must match, and terminal tool status revokes before emit."""

    def test_permission_without_id_and_update_with_id_block_queued_allow(self):
        for shape in ('permission_without_id', 'update_with_id'):
            for status in ('completed', 'failed'):
                with self.subTest(shape=shape, status=status):
                    host = make_host()
                    go(host)
                    ask(host, '1')
                    clear(host)
                    host.pipe.room = 0
                    allow_reply = answer(host, '1')
                    self.assertFalse(allow_reply.done)
                    if shape == 'permission_without_id':
                        params = copy.deepcopy(PERMISSION['params'])
                        params['toolCall']['status'] = status
                        agy(host, {'jsonrpc': '2.0', 'method': 'session/request_permission', 'params': params})
                    else:
                        agy(host, {
                            'jsonrpc': '2.0', 'id': '9', 'method': 'session/update',
                            'params': {'sessionId': host.session_id,
                                       'update': {'sessionUpdate': 'tool_call_update',
                                                  'toolCallId': CALL_ID, 'status': status}},
                        })
                    host.pipe.room = BIG
                    host._pump()
                    assert_session_ended(self, host, allow_reply)
                    self.assertEqual(selected(host), [])

    def test_update_terminal_status_invalidates_before_emitting_update(self):
        host = make_host()
        go(host)
        ask(host, '1')
        clear(host)
        seen = []
        real_emit = host.emit

        def failing_emit(event):
            if event.get('type') == 'update':
                seen.append((CALL_ID in host.ended_tools, dict(host.pending)))
                raise RuntimeError('injected update failure')
            return real_emit(event)

        host.emit = failing_emit
        with self.assertRaises(RuntimeError):
            update(host, sessionUpdate='tool_call_update', toolCallId=CALL_ID, status='completed')
        self.assertEqual(seen, [(True, {})])


class NumericOverflowJsonTest(unittest.TestCase):
    """Rebuild r4 backlog 5: numeric float overflow (1e400, -1e999) must never decode or emit Infinity."""

    def test_overflowing_floats_end_the_session_and_never_emit_infinity(self):
        for literal in ('1e400', '-1e999'):
            with self.subTest(literal=literal):
                host = make_host()
                go(host)
                ask(host, '1')
                _client, peer = socket_client(self, host, pid=630)
                peer.sendall(b'{"id": 0, "op": "hello"}\n')
                for _ in range(3):
                    step(host)
                received(peer)
                raw = (f'{{"jsonrpc":"2.0","method":"session/update",'
                       f'"params":{{"sessionId":"{host.session_id}","update":{{"x":{literal}}}}}}}\n').encode()
                host.conn.feed(raw)
                host.mono.now += agy_acp_host.CLIENT_VERIFY + 0.01
                step(host)
                data = RevokedSubscriberTest.got(peer)
                self.assertNotIn(b'Infinity', data)
                for raw_line in data.splitlines():
                    if raw_line.strip():
                        acp_jsonrpc.decode(raw_line)
                assert_session_ended(self, host)

    def test_client_send_rejects_non_finite_floats_instead_of_emitting_infinity(self):
        """Crash-only rule 2 (r1 finding 3): encoding non-finite floats in our own output raises ValueError
        (crashing the host) instead of dropping one client while letting siblings continue."""
        host = make_host()
        client, _peer = socket_client(self, host, pid=631)
        with self.assertRaises(ValueError):
            client.send({'id': 1, 'ok': True, 'result': {'x': float('inf')}})
        self.assertEqual(bytes(client.outbuf), b'')


class PartialPromptExitStatusTest(unittest.TestCase):
    """Rebuild r5 backlog 7: a partial prompt that ends the session during SIGTERM/SIGHUP must exit with status 3."""

    def test_sigterm_or_sighup_during_partial_prompt_returns_exit_status_3(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig.name):
                pipe = RealPipe(self)
                host = make_host(pipe=pipe)
                prompt_reply = go(host, 'p' * 8192)
                self.assertTrue(host.conn._queue[0].started)
                host._on_signal(sig)
                drain(host)
                assert_session_ended(self, host, prompt_reply)
                host.agy = type('FakeAgy', (), {'returncode': 0})()
                host._stop_agy = lambda: None
                code = host._finish()
                self.assertEqual(code, 3)


# crash-only redesign (B1363 stage 1) --------------------------------------------------------------------------------
class CrashOnlyTest(unittest.TestCase):
    """Real-subprocess crash tests for every r4, r5 and r6 internal fault case.

    Each test starts a real host subprocess (with a thin test wrapper that injects one internal fault), a real
    fake_agy.py subprocess in its own process group (with a child sleep process in that group), and a real
    fake_tether.py subprocess running HostClient. When the fault triggers, the host must exit 3 via os._exit,
    agy's entire process group must be gone, no Allow ("selected") may reach agy, and HostClient must settle
    every open operation as session_ended (each exactly once).
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='acpc')
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.work = Path(os.path.realpath(self.tmp)) / 'work'
        self.work.mkdir()
        settings = self.tmp / 'home/.gemini/antigravity-cli/settings.json'
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({'trustedWorkspaces': [str(self.work)]}))
        self.agy = self.tmp / 'agy'
        self.agy_pids = self.tmp / 'agy.pids'
        self.child_pid_file = self.tmp / 'agy.child.pid'
        self.agy.write_text(f'#!/bin/sh\necho $$ >> {self.agy_pids}\nexec {sys.executable} {FIXTURES / "fake_agy.py"} "$@"\n')
        self.agy.chmod(0o700)
        self.runtime = self.tmp / 'rt'
        self.agy_log = self.tmp / 'agy.log'
        self.child_pid = None
        self.agy_pidfd = None
        self.child_pidfd = None
        self.agy_start = None
        self.child_start = None
        self._run_seq = 0

    def start_host(self, patch_code, *args, hold_config=False, env=None):
        close_fd(self.agy_pidfd)
        close_fd(self.child_pidfd)
        self.agy_pidfd = self.child_pidfd = None
        self.agy_start = self.child_start = None
        self._run_seq += 1
        self.runtime = self.tmp / f'rt{self._run_seq}'
        self.agy_log = self.tmp / f'agy{self._run_seq}.log'
        self.child_pid_file = self.tmp / f'agy{self._run_seq}.child.pid'
        self.child_pid = None
        self.tether = Tether(self)
        launcher = self.tmp / 'run_host.py'
        launcher.write_text(
            f'import sys\n'
            f'sys.path.insert(0, {str(HERE)!r})\n'
            f'import acp_jsonrpc, agy_acp_host, os, procinfo, signal, threading\n'
            # The settings and the start of the session never expire on a busy machine. A test that needs an expired
            # setting expires it itself.
            f'agy_acp_host.CONFIG_TIMEOUT = 3600.0\n'
            f'{NO_START_LIMIT}\n'
            f'{patch_code}\n'
            f'sys.exit(agy_acp_host.main())\n'
        )
        run_env = {
            **os.environ,
            'MOBILE_TMUX_HOME': str(self.tmp / 'home'),
            'FAKE_AGY_LOG': str(self.agy_log),
            'FAKE_AGY_CHILD_PID': str(self.child_pid_file),
            **(env or {}),
        }
        if hold_config:
            run_env['FAKE_AGY_HOLD_CONFIG'] = '1'
        self.host = subprocess.Popen(
            [sys.executable, str(launcher), '--cwd', str(self.work), '--pane', '%999',
             '--agy', str(self.agy), '--port', str(self.tether.port), '--tether-host', '127.0.0.1',
             '--server-script', str(FIXTURES / 'fake_tether.py'), '--runtime-dir', str(self.runtime), *args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=run_env,
            start_new_session=True,
        )
        self.addCleanup(self._cleanup_procs)
        self.out = Lines(self.host.stdout)
        self.out.wait(lambda line: 'ready: session' in line)
        [self.ready] = sorted(self.runtime.glob('*.ready.json'))
        self.info = json.loads(self.ready.read_text())
        self.agy_pid = int(self.out.wait(lambda line: 'started agy acp' in line).split('(pid ')[1].split(')')[0])
        self.child_pid = int(self.child_pid_file.read_text())  # agy writes it before it answers the host
        self.agy_start = proc_start_ticks(self.agy_pid)
        self.child_start = proc_start_ticks(self.child_pid)
        self.agy_pidfd = open_pidfd(self.agy_pid)
        self.child_pidfd = open_pidfd(self.child_pid)
        self.assertTrue(alive(self.agy_pid, start_ticks=self.agy_start))
        self.assertTrue(alive(self.child_pid, start_ticks=self.child_start))
        self.open_client('c1')
        return self.req_wait('c1', 'hello', rid='h1')['result']

    def _cleanup_procs(self):
        close_fd(self.agy_pidfd)
        close_fd(self.child_pidfd)
        self.agy_pidfd = self.child_pidfd = None
        host, self.host = getattr(self, 'host', None), None
        if host is not None:
            if host.poll() is None:
                host.kill()
            host.wait()
            for stream in (host.stdin, host.stdout):
                try:
                    stream.close()
                except OSError:
                    pass
        pids = []
        if self.agy_pids.exists():
            pids.extend(int(p) for p in self.agy_pids.read_text().split())
        if self.child_pid is not None:
            pids.append(self.child_pid)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def open_client(self, name):
        self.tether.command({'open': name, 'socket': self.info['socket']})
        self.tether.lines.wait(lambda line: json.loads(line).get('opened') == name)

    def req_send(self, name, op, rid, **fields):
        self.tether.command({'req': name, 'request': {'id': rid, 'op': op, **fields}})

    def req_wait(self, name, op, rid, **fields):
        self.req_send(name, op, rid, **fields)
        return self.wait_settled(name, rid)

    def wait_settled(self, name, rid):
        def match(line):
            obj = json.loads(line)
            return obj.get('client') == name and 'settled' in obj and obj['settled'].get('id') == rid
        return json.loads(self.tether.lines.wait(match))['settled']

    def wait_event(self, name, pred):
        def match(line):
            obj = json.loads(line)
            return obj.get('client') == name and 'event' in obj and pred(obj['event'])
        return json.loads(self.tether.lines.wait(match))['event']

    def all_settled(self, name):
        with self.tether.lines.cond:
            items = list(self.tether.lines.items)
        out = []
        for raw in items:
            if raw is None:
                continue
            obj = json.loads(raw)
            if obj.get('client') == name and 'settled' in obj:
                out.append(obj['settled'])
        return out

    def wait_agy_stopped(self):
        """Send SIGSTOP to fake_agy and wait until every thread in its process is in kernel State: T (stopped)."""
        os.kill(self.agy_pid, signal.SIGSTOP)
        task_dir = Path(f'/proc/{self.agy_pid}/task')
        while alive(self.agy_pid, start_ticks=self.agy_start):
            try:
                tasks = list(task_dir.iterdir())
                if tasks and all(
                    any(line.startswith('State:\tT') for line in (t / 'status').read_text().splitlines())
                    for t in tasks
                ):
                    return
            except FileNotFoundError:
                pass
            time.sleep(0.005)
        self.fail(f'fake_agy pid {self.agy_pid} exited before it stopped')

    def pause_and_fill_agy_pipe(self):
        """SIGSTOP fake_agy, wait until all its threads are stopped, and fill its 4096-byte stdin pipe to 0 free bytes."""
        self.wait_agy_stopped()
        fd = os.open(f'/proc/{self.agy_pid}/fd/0', os.O_WRONLY | os.O_NONBLOCK)
        try:
            fcntl.fcntl(fd, F_SETPIPE_SZ, 4096)
            for chunk in (b'\n' * 1024, b'\n' * 64, b'\n'):
                while True:
                    try:
                        os.write(fd, chunk)
                    except BlockingIOError:
                        break
        finally:
            os.close(fd)

    def resume_agy(self):
        try:
            os.kill(self.agy_pid, signal.SIGCONT)
        except ProcessLookupError:
            pass

    def binding(self, snap, pending, option='allow'):
        return {
            'pane': '%999', 'instance': snap['instance'], 'session': snap['session_id'],
            'request_id': pending['request_id'], 'approval_id': pending['approval_id'],
            'tool_call_id': pending['tool_call_id'], 'option_id': option,
        }

    def assert_crashed_cleanly(self, *, expect_no_allow=True):
        code = self.host.wait()
        self.out.wait_eof()
        self.assertEqual(code, 3, f'host exited {code}, expected crash exit 3; out={self.out.text()!r}')
        self.assertNotIn('stopped:', self.out.text(), 'host ran graceful _finish() instead of os._exit(3)')
        self.assertTrue(
            wait_gone(self.agy_pid, pidfd=self.agy_pidfd, start_ticks=self.agy_start),
            f'agy process survived host crash ({proc_diag(self.agy_pid)}; out={self.out.text()!r})',
        )
        self.assertTrue(
            wait_gone(self.child_pid, pidfd=self.child_pidfd, start_ticks=self.child_start),
            f'child in agy process group survived host crash ({proc_diag(self.child_pid)}; out={self.out.text()!r})',
        )
        if expect_no_allow and self.agy_log.exists():
            self.assertNotIn('"selected"', self.agy_log.read_text(), 'Allow reached agy!')

    def test_r4_1_cancel_emit_failure_crashes_and_blocks_allow(self):
        """r4-1: pending_removed emit raises during cancel while Allow is queued on full pipe."""
        patch = (
            "real_emit = agy_acp_host.Host.emit\n"
            "def boom_emit(self, event):\n"
            "    if event.get('type') == 'pending_removed':\n"
            "        raise RuntimeError('injected pending_removed failure')\n"
            "    return real_emit(self, event)\n"
            "agy_acp_host.Host.emit = boom_emit\n"
        )
        snap = self.start_host(patch)
        self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask-many 2')['ok'])
        p1 = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
        p2 = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
        turn = self.req_wait('c1', 'snapshot', 's1')['result']['turn']['token']
        self.pause_and_fill_agy_pipe()
        self.req_send('c1', 'answer', 'ans1', **self.binding(snap, p2, 'allow'))
        self.req_wait('c1', 'snapshot', 's2')  # ensures ans1 was queued in host
        self.req_send('c1', 'cancel', 'can1', session=snap['session_id'], turn=turn)
        self.assert_crashed_cleanly(expect_no_allow=True)
        self.assertEqual(self.wait_settled('c1', 'ans1')['code'], 'outcome_unknown')
        self.assertEqual(self.wait_settled('c1', 'can1')['code'], 'session_ended')

    def test_r4_3_timer_callback_failure_crashes_and_settles_all_settings(self):
        """r4-3: session_ended emit failure during 10 expiring settings, and send failure during 3 expiring settings."""
        # The settings time out together when the file appears, after agy has read them all: on a real, short timeout a
        # slow host drops a setting before it writes it, and then fewer than 9 answers are late.
        expire = self.tmp / 'expire'
        expire_patch = (
            "real_timers = agy_acp_host.Host._run_timers\n"
            "def run_timers(self):\n"
            f"    if os.path.exists({str(expire)!r}):\n"
            "        for item in self._timers:\n"
            "            if getattr(item[1], '__qualname__', '') == 'Host.set_config.<locals>.timeout':\n"
            "                item[0] = 0\n"
            "    real_timers(self)\n"
            "agy_acp_host.Host._run_timers = run_timers\n"
        )
        for mode, count, patch in (
            ('emit_session_ended', 10,
             "real_emit = agy_acp_host.Host.emit\n"
             "def boom_emit(self, event):\n"
             "    if event.get('type') == 'session_ended':\n"
             "        raise RuntimeError('injected session_ended emit failure')\n"
             "    return real_emit(self, event)\n"
             "agy_acp_host.Host.emit = boom_emit\n"),
            ('timer_reply_send', 3,
             "real_send = agy_acp_host.Client.send\n"
             "def boom_send(self, obj):\n"
             "    if isinstance(obj, dict) and obj.get('id') == 'cfg1':\n"
             "        raise RuntimeError('injected timer reply failure')\n"
             "    return real_send(self, obj)\n"
             "agy_acp_host.Client.send = boom_send\n"),
        ):
            with self.subTest(mode=mode):
                expire.unlink(missing_ok=True)
                snap = self.start_host(expire_patch + patch, hold_config=True)
                for i in range(1, count + 1):
                    val = ('plan', 'default')[i % 2]
                    self.req_send('c1', 'set_config', f'cfg{i}', session=snap['session_id'], config_id='mode', value=val)
                while self.agy_log.read_text().count('"session/set_config_option"') < count:
                    self.assertIsNone(self.host.poll(), 'the host exited before agy read every setting')
                    time.sleep(0.01)
                expire.touch()
                self.assert_crashed_cleanly(expect_no_allow=True)
                settled = [self.wait_settled('c1', f'cfg{i}') for i in range(1, count + 1)]
                if mode == 'emit_session_ended':
                    for r in settled:
                        self.assertIn(r['code'], ('expired', 'session_ended'), f'unexpected reply {r}')
                    self.assertEqual(settled[-1]['code'], 'session_ended')
                else:
                    for r in settled:
                        self.assertEqual(r['code'], 'session_ended', f'unexpected reply {r}')
                self.tether.stop()
                self._cleanup_procs()

    def test_r4_4_client_send_failure_crashes_for_every_op(self):
        """r4-4 (and r1 rule 6): Client.send raising on reply for prompt, answer (Allow), set_config, cancel crashes
        the host (exit 3, agy group killed) and HostClient settles the op as session_ended. Note: for answer, the
        reply callback runs AFTER the authorized atomic Allow was written to agy's pipe, so a complete Allow can
        precede this post-write crash; Tether then sees session_ended (uncertain acknowledgement of a committed op)."""
        for what in ('prompt', 'answer', 'set_config', 'cancel'):
            with self.subTest(what=what):
                patch = (
                    "real_send = agy_acp_host.Client.send\n"
                    "def boom_send(self, obj):\n"
                    "    if isinstance(obj, dict) and obj.get('id') == 'op1':\n"
                    "        raise RuntimeError('injected Client.send failure')\n"
                    "    return real_send(self, obj)\n"
                    "agy_acp_host.Client.send = boom_send\n"
                )
                snap = self.start_host(patch)
                if what == 'prompt':
                    self.req_send('c1', 'prompt', 'op1', session=snap['session_id'], text='say hi')
                elif what == 'answer':
                    self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
                    pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
                    self.req_send('c1', 'answer', 'op1', **self.binding(snap, pending, 'allow'))
                elif what == 'set_config':
                    self.req_send('c1', 'set_config', 'op1', session=snap['session_id'], config_id='mode', value='plan')
                else:
                    self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='wait')['ok'])
                    turn = self.wait_event('c1', lambda e: e['type'] == 'turn_started')['turn']
                    self.req_send('c1', 'cancel', 'op1', session=snap['session_id'], turn=turn)
                # Pre-write faults block Allow; here Client.send fails post-write after an authorized Allow.
                # For answer and prompt, HostClient reports outcome_unknown (sent, not confirmed), never session_ended.
                self.assert_crashed_cleanly(expect_no_allow=(what != 'answer'))
                settled = self.wait_settled('c1', 'op1')
                expected_code = 'outcome_unknown' if what in ('answer', 'prompt') else 'session_ended'
                self.assertEqual((settled['ok'], settled['code']), (False, expected_code))
                self.tether.stop()
                self._cleanup_procs()

    def test_r5_1_refusal_log_failure_crashes_and_blocks_allow(self):
        """r5-1: pane_log.write or say raising on peer refusal crashes host and blocks queued Allow."""
        for fault in ('pane_write', 'say'):
            with self.subTest(fault=fault):
                if fault == 'pane_write':
                    log_patch = (
                        "real_write = agy_acp_host.PaneWriter.write\n"
                        "def boom_write(self, text):\n"
                        "    if 'refused pid' in text:\n"
                        "        raise RuntimeError('injected pane_log.write failure')\n"
                        "    return real_write(self, text)\n"
                        "agy_acp_host.PaneWriter.write = boom_write\n"
                    )
                else:
                    log_patch = (
                        "real_say = agy_acp_host.Host.say\n"
                        "def boom_say(self, text):\n"
                        "    if 'refused pid' in str(text):\n"
                        "        raise RuntimeError('injected Host.say failure')\n"
                        "    return real_say(self, text)\n"
                        "agy_acp_host.Host.say = boom_say\n"
                    )
                patch = (
                    "state = {'arm': False, 'fired': False}\n"
                    "real_verify = agy_acp_host.PeerGate.verify\n"
                    "def one_shot_refusal(self, peer):\n"
                    "    if state['arm'] and not state['fired']:\n"
                    "        state['fired'] = True\n"
                    "        raise agy_acp_host.Refused('transient listener change')\n"
                    "    return real_verify(self, peer)\n"
                    "agy_acp_host.PeerGate.verify = one_shot_refusal\n"
                    "real_answer = agy_acp_host.Host.answer\n"
                    "def arm_on_answer(self, *a, **kw):\n"
                    "    res = real_answer(self, *a, **kw)\n"
                    "    state['arm'] = True\n"
                    "    return res\n"
                    "agy_acp_host.Host.answer = arm_on_answer\n"
                    + log_patch
                )
                snap = self.start_host(patch, hold_config=True)
                self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
                pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
                self.pause_and_fill_agy_pipe()
                self.req_send('c1', 'set_config', 'cfg1', session=snap['session_id'], config_id='mode', value='plan')
                self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
                self.req_wait('c1', 'snapshot', 's1')
                self.resume_agy()
                self.assert_crashed_cleanly(expect_no_allow=True)
                self.assertEqual(self.wait_settled('c1', 'cfg1')['code'], 'session_ended')
                self.assertEqual(self.wait_settled('c1', 'ans1')['code'], 'outcome_unknown')
                self.tether.stop()
                self._cleanup_procs()
                self.agy_log.unlink(missing_ok=True)
                self.child_pid_file.unlink(missing_ok=True)

    def test_r5_2_revoked_sibling_finish_failure_crashes_before_flush(self):
        """r5-2: Client.finish failing on first same-PID client crashes host; sibling never receives secret event."""
        patch = (
            "real_finish = agy_acp_host.Client.finish\n"
            "fired = {'done': False}\n"
            "def boom_finish(self):\n"
            "    if not fired['done']:\n"
            "        fired['done'] = True\n"
            "        raise RuntimeError('injected Client.finish failure')\n"
            "    return real_finish(self)\n"
            "agy_acp_host.Client.finish = boom_finish\n"
        )
        snap = self.start_host(patch)
        self.open_client('c2')
        self.req_wait('c2', 'hello', 'h2')
        self.tether.command({'unlisten': True})
        self.tether.lines.wait(lambda line: 'unlistened' in line)
        self.req_send('c1', 'snapshot', 's1')
        self.assert_crashed_cleanly(expect_no_allow=True)
        self.assertEqual(self.wait_settled('c1', 's1')['code'], 'session_ended')

    def test_r5_3_cancel_notify_or_encode_failure_crashes_and_blocks_allow(self):
        """r5-3: conn.notify or acp_jsonrpc.encode raising on session/cancel crashes host and blocks Allow."""
        for fault in ('notify', 'encode'):
            with self.subTest(fault=fault):
                if fault == 'notify':
                    patch = (
                        "real_notify = acp_jsonrpc.Connection.notify\n"
                        "def boom_notify(self, method, params, **kw):\n"
                        "    if method == 'session/cancel':\n"
                        "        raise RuntimeError('injected notify failure')\n"
                        "    return real_notify(self, method, params, **kw)\n"
                        "acp_jsonrpc.Connection.notify = boom_notify\n"
                    )
                else:
                    patch = (
                        "real_encode = acp_jsonrpc.encode\n"
                        "def boom_encode(frame):\n"
                        "    if isinstance(frame, dict) and frame.get('method') == 'session/cancel':\n"
                        "        raise RuntimeError('injected encode failure')\n"
                        "    return real_encode(frame)\n"
                        "acp_jsonrpc.encode = boom_encode\n"
                    )
                snap = self.start_host(patch)
                self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
                pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
                turn = self.req_wait('c1', 'snapshot', 's1')['result']['turn']['token']
                self.pause_and_fill_agy_pipe()
                self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
                self.req_wait('c1', 'snapshot', 's2')
                self.req_send('c1', 'cancel', 'can1', session=snap['session_id'], turn=turn)
                self.assert_crashed_cleanly(expect_no_allow=True)
                self.assertEqual(self.wait_settled('c1', 'ans1')['code'], 'outcome_unknown')
                self.assertEqual(self.wait_settled('c1', 'can1')['code'], 'session_ended')
                self.tether.stop()
                self._cleanup_procs()
                self.agy_log.unlink(missing_ok=True)
                self.child_pid_file.unlink(missing_ok=True)

    def test_r5_4_shutdown_event_or_step_failure_crashes_and_kills_agy(self):
        """r5-4: closing send failure or cancel failure during SIGTERM/SIGHUP crashes host and settles open op."""
        for name, sig, patch in (
            ('closing_send_sigterm', signal.SIGTERM,
             "real_send = agy_acp_host.Client.send\n"
             "def boom_closing(self, obj):\n"
             "    ev = obj.get('event') if isinstance(obj, dict) else None\n"
             "    if isinstance(ev, dict) and ev.get('type') == 'state' and ev.get('state') == 'closing':\n"
             "        raise RuntimeError('injected closing send failure')\n"
             "    return real_send(self, obj)\n"
             "agy_acp_host.Client.send = boom_closing\n"),
            ('closing_send_sighup', signal.SIGHUP,
             "real_send = agy_acp_host.Client.send\n"
             "def boom_closing(self, obj):\n"
             "    ev = obj.get('event') if isinstance(obj, dict) else None\n"
             "    if isinstance(ev, dict) and ev.get('type') == 'state' and ev.get('state') == 'closing':\n"
             "        raise RuntimeError('injected closing send failure')\n"
             "    return real_send(self, obj)\n"
             "agy_acp_host.Client.send = boom_closing\n"),
            ('shutdown_cancel_failure', signal.SIGTERM,
             "def boom_cancel(self, *a, **kw):\n"
             "    raise RuntimeError('injected shutdown cancel failure')\n"
             "agy_acp_host.Host.cancel = boom_cancel\n"),
        ):
            with self.subTest(name=name):
                snap = self.start_host(patch, hold_config=True)
                self.req_send('c1', 'set_config', 'cfg1', session=snap['session_id'], config_id='mode', value='plan')
                self.req_wait('c1', 'snapshot', 's1')
                os.kill(self.host.pid, sig)
                self.assert_crashed_cleanly(expect_no_allow=True)
                self.assertEqual(self.wait_settled('c1', 'cfg1')['code'], 'session_ended')
                self.tether.stop()
                self._cleanup_procs()
                self.agy_log.unlink(missing_ok=True)
                self.child_pid_file.unlink(missing_ok=True)

    def test_r5_6_and_r6_5_cancel_waiter_send_failure_crashes_with_shared_session_ended(self):
        """r5-6 & r6-5: 2/4 waiters send fails (or appends then raises), or a later cancel send fails -> crash."""
        for mode, count in (('raise_before_append', 2), ('raise_before_append', 4), ('append_then_raise', 2)):
            with self.subTest(mode=mode, count=count):
                if mode == 'raise_before_append':
                    patch = (
                        "real_send = agy_acp_host.Client.send\n"
                        "def boom_second(self, obj):\n"
                        "    if isinstance(obj, dict) and obj.get('id') == 'can2':\n"
                        "        raise RuntimeError('injected 2nd waiter send failure')\n"
                        "    return real_send(self, obj)\n"
                        "agy_acp_host.Client.send = boom_second\n"
                    )
                else:
                    patch = (
                        "real_send = agy_acp_host.Client.send\n"
                        "def append_then_boom(self, obj):\n"
                        "    real_send(self, obj)\n"
                        "    if isinstance(obj, dict) and obj.get('id') == 'can2':\n"
                        "        raise RuntimeError('injected post-append send failure')\n"
                        "agy_acp_host.Client.send = append_then_boom\n"
                    )
                snap = self.start_host(patch)
                names = ['c1']
                for idx in range(2, count + 1):
                    name = f'c{idx}'
                    self.open_client(name)
                    self.req_wait(name, 'hello', f'h{idx}')
                    names.append(name)
                self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='wait')['ok'])
                turn = self.wait_event('c1', lambda e: e['type'] == 'turn_started')['turn']
                self.pause_and_fill_agy_pipe()
                for idx, name in enumerate(names, 1):
                    self.req_send(name, 'cancel', f'can{idx}', session=snap['session_id'], turn=turn)
                for idx, name in enumerate(names, 1):
                    self.req_wait(name, 'snapshot', f's{idx}')
                self.resume_agy()
                self.assert_crashed_cleanly(expect_no_allow=True)
                for idx, name in enumerate(names, 1):
                    r = self.wait_settled(name, f'can{idx}')
                    self.assertEqual((r['ok'], r['code']), (False, 'session_ended'))
                    self.assertEqual([m for m in self.all_settled(name) if m.get('id') == f'can{idx}'], [r])
                self.tether.stop()
                self._cleanup_procs()

        with self.subTest(mode='later_cancel_after_first_succeeded'):
            patch = (
                "real_send = agy_acp_host.Client.send\n"
                "def boom_later(self, obj):\n"
                "    if isinstance(obj, dict) and obj.get('id') == 'can_late':\n"
                "        raise RuntimeError('injected later cancel send failure')\n"
                "    return real_send(self, obj)\n"
                "agy_acp_host.Client.send = boom_later\n"
            )
            snap = self.start_host(patch)
            self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
            self.wait_event('c1', lambda e: e['type'] == 'pending_added')
            turn = self.req_wait('c1', 'snapshot', 's1')['result']['turn']['token']
            # Pause agy before cancelling? No, let first cancel write to agy while agy is paused after receiving it:
            # Instead, pause agy AFTER session/cancel is written so the turn stays open while can1 succeeds.
            self.wait_agy_stopped()
            r1 = self.req_wait('c1', 'cancel', 'can1', session=snap['session_id'], turn=turn)
            self.assertTrue(r1['ok'])
            self.req_send('c1', 'cancel', 'can_late', session=snap['session_id'], turn=turn)
            self.assert_crashed_cleanly(expect_no_allow=True)
            r2 = self.wait_settled('c1', 'can_late')
            self.assertEqual((r2['ok'], r2['code']), (False, 'session_ended'))
            self.tether.stop()
            self._cleanup_procs()

    def test_r6_1_admission_peer_check_failure_blocks_queued_allow(self):
        """r6-1: listener lookup failure at admission (RuntimeError crashes; OSError revokes same-PID sibling)."""
        with self.subTest(kind='unexpected_error_crashes'):
            patch = (
                "state = {'arm': False}\n"
                "real_inodes = procinfo.listen_socket_inodes\n"
                "def boom_inodes(*a, **kw):\n"
                "    if state['arm']:\n"
                "        raise RuntimeError('injected listener lookup failure')\n"
                "    return real_inodes(*a, **kw)\n"
                "procinfo.listen_socket_inodes = boom_inodes\n"
                "real_admit = agy_acp_host.Host._admit\n"
                "seen = {'n': 0}\n"
                "def arm_second_admit(self, sock):\n"
                "    seen['n'] += 1\n"
                "    if seen['n'] == 2:\n"
                "        state['arm'] = True\n"
                "    return real_admit(self, sock)\n"
                "agy_acp_host.Host._admit = arm_second_admit\n"
            )
            snap = self.start_host(patch)
            self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
            pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
            self.pause_and_fill_agy_pipe()
            self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
            self.req_wait('c1', 'snapshot', 's1')
            self.open_client('c2')
            self.assert_crashed_cleanly(expect_no_allow=True)
            self.assertEqual(self.wait_settled('c1', 'ans1')['code'], 'outcome_unknown')
            self.tether.stop()
            self._cleanup_procs()
            self.agy_log.unlink(missing_ok=True)
            self.child_pid_file.unlink(missing_ok=True)

        with self.subTest(kind='oserror_revokes_same_pid_sibling'):
            patch = (
                "state = {'arm': False}\n"
                "real_inodes = procinfo.listen_socket_inodes\n"
                "def oserr_once(*a, **kw):\n"
                "    if state['arm']:\n"
                "        state['arm'] = False\n"
                "        raise OSError('injected /proc/net/tcp read error')\n"
                "    return real_inodes(*a, **kw)\n"
                "procinfo.listen_socket_inodes = oserr_once\n"
                "real_admit = agy_acp_host.Host._admit\n"
                "seen = {'n': 0}\n"
                "def arm_second_admit(self, sock):\n"
                "    seen['n'] += 1\n"
                "    if seen['n'] == 2:\n"
                "        state['arm'] = True\n"
                "    return real_admit(self, sock)\n"
                "agy_acp_host.Host._admit = arm_second_admit\n"
            )
            snap = self.start_host(patch)
            self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
            pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
            self.pause_and_fill_agy_pipe()
            self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
            self.req_wait('c1', 'snapshot', 's1')
            self.open_client('c2')
            # c1 must be revoked and its queued Allow dropped (never delivered when agy resumes)
            self.tether.lines.wait(lambda line: json.loads(line).get('client') == 'c1' and 'closed' in json.loads(line))
            self.resume_agy()
            # verify with a fresh client that the approval is still pending and Allow never reached agy
            self.open_client('c3')
            after = self.req_wait('c3', 'snapshot', 's3')['result']
            self.assertEqual(len(after['pending']), 1)
            self.assertNotIn('"selected"', self.agy_log.read_text())
            self.tether.stop()
            self._cleanup_procs()
            self.agy_log.unlink(missing_ok=True)
            self.child_pid_file.unlink(missing_ok=True)

    def test_r6_2_write_check_or_hold_failure_crashes_and_blocks_allow(self):
        """r6-2: _offered() or _hold() raising crashes host immediately; Allow never reaches agy."""
        for target in ('_offered', '_hold'):
            with self.subTest(target=target):
                if target == '_offered':
                    patch = (
                        "def boom_offered(self, *a, **kw):\n"
                        "    raise RuntimeError('injected _offered failure')\n"
                        "agy_acp_host.Host._offered = boom_offered\n"
                    )
                else:
                    patch = (
                        "state = {'arm': False}\n"
                        "real_hold = agy_acp_host.Host._hold\n"
                        "def boom_hold(self, frame):\n"
                        "    if state['arm']:\n"
                        "        raise RuntimeError('injected _hold failure')\n"
                        "    return real_hold(self, frame)\n"
                        "agy_acp_host.Host._hold = boom_hold\n"
                        "real_answer = agy_acp_host.Host.answer\n"
                        "def arm_on_answer(self, *a, **kw):\n"
                        "    res = real_answer(self, *a, **kw)\n"
                        "    state['arm'] = True\n"
                        "    return res\n"
                        "agy_acp_host.Host.answer = arm_on_answer\n"
                    )
                snap = self.start_host(patch, hold_config=True)
                self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
                pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
                self.pause_and_fill_agy_pipe()
                self.req_send('c1', 'set_config', 'cfg1', session=snap['session_id'], config_id='mode', value='plan')
                self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
                if target == '_offered':
                    self.req_wait('c1', 'snapshot', 's1')
                    self.resume_agy()
                self.assert_crashed_cleanly(expect_no_allow=True)
                self.assertEqual(self.wait_settled('c1', 'cfg1')['code'], 'session_ended')
                self.assertEqual(self.wait_settled('c1', 'ans1')['code'], 'outcome_unknown')
                self.tether.stop()
                self._cleanup_procs()
                self.agy_log.unlink(missing_ok=True)
                self.child_pid_file.unlink(missing_ok=True)

    def test_r6_3_after_timer_failure_in_set_config_crashes(self):
        """r6-3: _after() raising in set_config crashes host; setting is not applied and settles as session_ended."""
        for value in ('plan', 'default'):
            with self.subTest(value=value):
                patch = (
                    "def boom_after(self, delay, fn):\n"
                    "    raise RuntimeError('injected _after failure')\n"
                    "agy_acp_host.Host._after = boom_after\n"
                )
                snap = self.start_host(patch)
                self.req_send('c1', 'set_config', 'cfg1', session=snap['session_id'], config_id='mode', value=value)
                self.assert_crashed_cleanly(expect_no_allow=True)
                settled = self.wait_settled('c1', 'cfg1')
                self.assertEqual((settled['ok'], settled['code']), (False, 'session_ended'))
                self.assertNotIn('"session/set_config_option"', self.agy_log.read_text())
                self.tether.stop()
                self._cleanup_procs()
                self.agy_log.unlink(missing_ok=True)
                self.child_pid_file.unlink(missing_ok=True)

    def test_r6_4_waitid_or_watchdog_start_failure_crashes_and_kills_agy(self):
        """r6-4: os.waitid() failure or watchdog.start() failure crashes host, kills agy's group, settles ops."""
        with self.subTest(fault='waitid'):
            patch = (
                "state = {'arm': False}\n"
                "real_waitid = os.waitid\n"
                "def boom_waitid(*a, **kw):\n"
                "    if state['arm']:\n"
                "        raise OSError(22, 'injected waitid error')\n"
                "    return real_waitid(*a, **kw)\n"
                "os.waitid = boom_waitid\n"
                "real_set = agy_acp_host.Host.set_config\n"
                "def arm_on_set(self, *a, **kw):\n"
                "    res = real_set(self, *a, **kw)\n"
                "    state['arm'] = True\n"
                "    return res\n"
                "agy_acp_host.Host.set_config = arm_on_set\n"
            )
            snap = self.start_host(patch, hold_config=True)
            self.req_send('c1', 'set_config', 'cfg1', session=snap['session_id'], config_id='mode', value='plan')
            self.assert_crashed_cleanly(expect_no_allow=True)
            self.assertEqual(self.wait_settled('c1', 'cfg1')['code'], 'session_ended')
            self.tether.stop()
            self._cleanup_procs()
            self.agy_log.unlink(missing_ok=True)
            self.child_pid_file.unlink(missing_ok=True)

        with self.subTest(fault='watchdog_start'):
            patch = (
                "def boom_start(self):\n"
                "    raise RuntimeError('injected watchdog start failure')\n"
                "threading.Timer.start = boom_start\n"
            )
            snap = self.start_host(patch, hold_config=True)
            self.req_send('c1', 'set_config', 'cfg1', session=snap['session_id'], config_id='mode', value='plan')
            self.req_wait('c1', 'snapshot', 's1')
            os.kill(self.host.pid, signal.SIGTERM)
            self.assert_crashed_cleanly(expect_no_allow=True)
            self.assertEqual(self.wait_settled('c1', 'cfg1')['code'], 'session_ended')
            self.tether.stop()
            self._cleanup_procs()
            self.agy_log.unlink(missing_ok=True)
            self.child_pid_file.unlink(missing_ok=True)

    def test_r6_6_kill_group_or_abort_failure_during_end_session_still_crashes_and_kills_agy(self):
        """r6-6: _kill_group() or conn.abort() failing during _end_session() still crashes and kills agy's group."""
        for fault in ('kill_group', 'abort'):
            with self.subTest(fault=fault):
                if fault == 'kill_group':
                    patch = (
                        "def boom_kill(self):\n"
                        "    raise RuntimeError('injected _kill_group failure')\n"
                        "agy_acp_host.Host._kill_group = boom_kill\n"
                    )
                else:
                    patch = (
                        "def boom_abort(self, reason='aborted'):\n"
                        "    raise RuntimeError('injected conn.abort failure')\n"
                        "acp_jsonrpc.Connection.abort = boom_abort\n"
                    )
                snap = self.start_host(patch, hold_config=True)
                self.req_send('c1', 'set_config', 'cfg1', session=snap['session_id'], config_id='mode', value='plan')
                self.req_wait('c1', 'snapshot', 's1')
                self.req_send('c1', 'prompt', 'p1', session=snap['session_id'], text='junk')
                self.assert_crashed_cleanly(expect_no_allow=True)
                self.assertEqual(self.wait_settled('c1', 'cfg1')['code'], 'session_ended')
                self.tether.stop()
                self._cleanup_procs()
                self.agy_log.unlink(missing_ok=True)
                self.child_pid_file.unlink(missing_ok=True)

    def test_r6_7_close_followed_by_snapshot_in_same_batch_retires_approvals(self):
        """r6-7 (backlog): close + snapshot in the same socket batch shows closing, cancelling=True, pending=[]."""
        for count in (1, 3):
            with self.subTest(count=count):
                host = make_host()
                go(host)
                for i in range(1, count + 1):
                    ask(host, str(i), toolCallId=f'call-{i}')
                clear(host)
                _client, peer = socket_client(self, host, pid=700 + count)
                batch = (
                    json.dumps({'id': 1, 'op': 'close', 'session': host.session_id}) + '\n'
                    + json.dumps({'id': 2, 'op': 'snapshot'}) + '\n'
                ).encode()
                peer.sendall(batch)
                for _ in range(3):
                    step(host)
                host.mono.now += agy_acp_host.CLIENT_VERIFY + 0.01
                step(host)
                got = {m['id']: m for m in received(peer) if 'id' in m}
                self.assertTrue(got[1]['ok'])
                snap = got[2]['result']
                self.assertEqual(snap['state'], 'closing')
                self.assertTrue(snap['turn']['cancelling'])
                self.assertEqual(snap['pending'], [])

    # review r1 (round 2) crash-only rules ---------------------------------------------------------------------------
    def test_r1_1_admission_peer_credentials_oserror_crashes_and_blocks_allow(self):
        """r1 #1: OSError in peer_credentials() during admission crashes host; queued Allow never reaches agy."""
        patch = (
            "real_creds = agy_acp_host.peer_credentials\n"
            "real_admit = agy_acp_host.Host._admit\n"
            "state = {'admits': 0, 'arm': False}\n"
            "def track_admit(self, sock):\n"
            "    state['admits'] += 1\n"
            "    if state['admits'] >= 2:\n"
            "        state['arm'] = True\n"
            "    return real_admit(self, sock)\n"
            "agy_acp_host.Host._admit = track_admit\n"
            "def boom_creds(conn):\n"
            "    if state['arm']:\n"
            "        raise OSError(22, 'injected peer_credentials OSError')\n"
            "    return real_creds(conn)\n"
            "agy_acp_host.peer_credentials = boom_creds\n"
        )
        snap = self.start_host(patch)
        self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
        pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
        self.pause_and_fill_agy_pipe()
        self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
        self.req_wait('c1', 'snapshot', 's1')
        self.open_client('c2')
        self.assert_crashed_cleanly(expect_no_allow=True)
        self.assertEqual(self.wait_settled('c1', 'ans1')['code'], 'outcome_unknown')

    def test_r1_2_signal_wakeup_pipe_eio_crashes_and_blocks_allow(self):
        """r1 #2: OSError(EIO) on signal wakeup pipe crashes host; queued Allow never reaches agy."""
        patch = (
            "import errno\n"
            "state = {'arm': False}\n"
            "real_read = os.read\n"
            "real_answer = agy_acp_host.Host.answer\n"
            "def arm_on_answer(self, *a, **kw):\n"
            "    res = real_answer(self, *a, **kw)\n"
            "    state['arm'] = self._wakeup\n"
            "    return res\n"
            "agy_acp_host.Host.answer = arm_on_answer\n"
            "def boom_read(fd, n):\n"
            "    if state['arm'] is not False and fd == state['arm']:\n"
            "        raise OSError(errno.EIO, 'injected wakeup EIO')\n"
            "    return real_read(fd, n)\n"
            "os.read = boom_read\n"
        )
        snap = self.start_host(patch)
        self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
        pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
        self.pause_and_fill_agy_pipe()
        self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
        self.assert_crashed_cleanly(expect_no_allow=True)
        self.assertEqual(self.wait_settled('c1', 'ans1')['code'], 'outcome_unknown')

    def test_r1_3_internal_reply_serialization_error_crashes_and_blocks_sibling_allow(self):
        """r1 #3: TypeError in json.dumps encoding our own reply crashes host; sibling's queued Allow never reaches agy."""
        patch = (
            "import json as _json\n"
            "real_dumps = _json.dumps\n"
            "def boom_dumps(obj, *a, **kw):\n"
            "    if isinstance(obj, dict) and obj.get('id') == 'snap_boom':\n"
            "        raise TypeError('injected internal serialization TypeError')\n"
            "    return real_dumps(obj, *a, **kw)\n"
            "_json.dumps = boom_dumps\n"
        )
        snap = self.start_host(patch)
        self.open_client('c2')
        self.req_wait('c2', 'hello', 'h2')
        self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
        pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
        self.pause_and_fill_agy_pipe()
        self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
        self.req_wait('c1', 'snapshot', 's1')
        self.req_send('c2', 'snapshot', 'snap_boom')
        self.assert_crashed_cleanly(expect_no_allow=True)
        self.assertEqual(self.wait_settled('c1', 'ans1')['code'], 'outcome_unknown')
        self.assertEqual(self.wait_settled('c2', 'snap_boom')['code'], 'session_ended')

    def test_r1_4_signal_at_agy_write_entry_never_delivers_allow(self):
        """r1 #4: real SIGTERM or SIGINT delivered right at _agy_write entry before os.write must never deliver Allow."""
        for sig_name, sig_num in (('SIGTERM', signal.SIGTERM), ('SIGINT', signal.SIGINT)):
            with self.subTest(sig=sig_name):
                patch = (
                    f"real_write = agy_acp_host.Host._agy_write\n"
                    f"fired = {{'done': False}}\n"
                    f"def sig_before_allow(self, view):\n"
                    f"    if not fired['done'] and b'\"selected\"' in bytes(view):\n"
                    f"        fired['done'] = True\n"
                    f"        os.kill(os.getpid(), {int(sig_num)})\n"
                    f"    return real_write(self, view)\n"
                    f"agy_acp_host.Host._agy_write = sig_before_allow\n"
                )
                snap = self.start_host(patch)
                self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
                pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
                self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
                rep = self.wait_settled('c1', 'ans1')
                self.assertFalse(rep['ok'], f'Allow must not succeed after {sig_name}, got {rep}')
                if sig_num == signal.SIGTERM:
                    code = self.host.wait()
                    self.assertEqual(code, 0)
                    self.assertTrue(wait_gone(self.agy_pid, pidfd=self.agy_pidfd, start_ticks=self.agy_start))
                    self.assertTrue(wait_gone(self.child_pid, pidfd=self.child_pidfd, start_ticks=self.child_start))
                else:
                    ended = self.wait_event('c1', lambda e: e['type'] == 'turn_ended')
                    self.assertEqual(ended['stop_reason'], 'cancelled')
                    self.assertEqual(rep['code'], 'stale')
                self.assertNotIn('"selected"', self.agy_log.read_text(), f'Allow reached agy despite {sig_name}!')
                self.tether.stop()
                self._cleanup_procs()

    def test_r1_5_base_exception_crashes_and_kills_agy_group(self):
        """r1 #5: SystemExit(0) and KeyboardInterrupt inside host loop hit _crash() -> exit 3, agy group dead, no Allow."""
        for expr in ('SystemExit(0)', 'KeyboardInterrupt()'):
            with self.subTest(exc=expr):
                patch = (
                    "state = {'arm': False}\n"
                    "real_hold = agy_acp_host.Host._hold\n"
                    f"def boom_hold(self, frame):\n"
                    f"    if state['arm']:\n"
                    f"        raise {expr}\n"
                    f"    return real_hold(self, frame)\n"
                    "agy_acp_host.Host._hold = boom_hold\n"
                    "real_answer = agy_acp_host.Host.answer\n"
                    "def arm_on_answer(self, *a, **kw):\n"
                    "    res = real_answer(self, *a, **kw)\n"
                    "    state['arm'] = True\n"
                    "    return res\n"
                    "agy_acp_host.Host.answer = arm_on_answer\n"
                )
                snap = self.start_host(patch)
                self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
                pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
                self.pause_and_fill_agy_pipe()
                self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
                self.assert_crashed_cleanly(expect_no_allow=True)
                self.assertEqual(self.wait_settled('c1', 'ans1')['code'], 'outcome_unknown')
                self.tether.stop()
                self._cleanup_procs()

    def test_r1_6_watchdog_callback_failure_crashes_and_kills_agy_group(self):
        """r1 #6: RuntimeError inside watchdog timer thread's _kill_group() hits _crash() -> exit 3, agy group dead."""
        patch = (
            "import time\n"
            "agy_acp_host.WATCHDOG = 0.2\n"
            "def stall_stop(self):\n"
            "    time.sleep(3600)\n"
            "agy_acp_host.Host._stop_agy = stall_stop\n"
            "def boom_kill(self):\n"
            "    raise RuntimeError('injected watchdog _kill_group failure')\n"
            "agy_acp_host.Host._kill_group = boom_kill\n"
        )
        snap = self.start_host(patch, hold_config=True)
        self.req_send('c1', 'set_config', 'cfg1', session=snap['session_id'], config_id='mode', value='plan')
        self.req_wait('c1', 'snapshot', 's1')
        os.kill(self.host.pid, signal.SIGTERM)
        self.assert_crashed_cleanly(expect_no_allow=True)
        self.assertEqual(self.wait_settled('c1', 'cfg1')['code'], 'session_ended')

    def test_r1_7_emergency_kill_retries_eintr_and_kills_entire_group(self):
        """r1 #7: one-shot InterruptedError on emergency os.killpg retries killpg so process-group children also die."""
        patch = (
            "state = {'arm': False, 'eintr': False}\n"
            "real_hold = agy_acp_host.Host._hold\n"
            "def boom_hold(self, frame):\n"
            "    if state['arm']:\n"
            "        raise RuntimeError('trigger emergency crash')\n"
            "    return real_hold(self, frame)\n"
            "agy_acp_host.Host._hold = boom_hold\n"
            "real_answer = agy_acp_host.Host.answer\n"
            "def arm_on_answer(self, *a, **kw):\n"
            "    res = real_answer(self, *a, **kw)\n"
            "    state['arm'] = True\n"
            "    return res\n"
            "agy_acp_host.Host.answer = arm_on_answer\n"
            "real_killpg = os.killpg\n"
            "def eintr_once(pgid, sig):\n"
            "    if not state['eintr']:\n"
            "        state['eintr'] = True\n"
            "        raise InterruptedError(4, 'injected EINTR')\n"
            "    return real_killpg(pgid, sig)\n"
            "os.killpg = eintr_once\n"
        )
        snap = self.start_host(patch)
        self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
        pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
        self.pause_and_fill_agy_pipe()
        self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
        self.assert_crashed_cleanly(expect_no_allow=True)
        self.assertEqual(self.wait_settled('c1', 'ans1')['code'], 'outcome_unknown')

    def test_r1_8_host_client_callback_failure_shuts_down_socket_and_blocks_allow(self):
        """r1 #8: when a HostClient callback raises, it shuts down its socket first so host drops queued Allow."""
        snap = self.start_host('')
        self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
        pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
        self.pause_and_fill_agy_pipe()
        self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
        # Send snapshot whose HostClient on_reply raises; HostClient must close socket BEFORE settling ans1.
        self.tether.command({'req': 'c1', 'request': {'id': 's1', 'op': 'snapshot'}, 'raise_on_reply': True})
        rep = self.wait_settled('c1', 'ans1')
        self.assertEqual((rep['ok'], rep['code']), (False, 'outcome_unknown'))
        self.resume_agy()
        # Open a second client to verify the host saw hangup, dropped Allow, and the approval is still pending.
        self.open_client('c2')
        after = self.req_wait('c2', 'snapshot', 's2')['result']
        self.assertEqual(len(after['pending']), 1)
        self.assertNotIn('"selected"', self.agy_log.read_text(), 'Allow reached agy after HostClient settled session_ended!')

    def test_r1_14_emergency_kill_never_signals_already_reaped_pid(self):
        """r1 #14: if agy.wait() reaps agy and then raises, _kill_agy_now() must not call os.killpg on that PID."""
        marker = self.tmp / 'killpg_after_reap.txt'
        patch = (
            f"import subprocess\n"
            f"reaped = {{'done': False}}\n"
            f"real_wait = subprocess.Popen.wait\n"
            f"def wait_then_boom(self, *a, **kw):\n"
            f"    res = real_wait(self, *a, **kw)\n"
            f"    reaped['done'] = True\n"
            f"    raise RuntimeError('injected error after real wait')\n"
            f"subprocess.Popen.wait = wait_then_boom\n"
            f"real_killpg = os.killpg\n"
            f"def track_killpg(pgid, sig):\n"
            f"    if reaped['done']:\n"
            f"        open({str(marker)!r}, 'a').write(f'{{pgid}}\\n')\n"
            f"    return real_killpg(pgid, sig)\n"
            f"os.killpg = track_killpg\n"
        )
        self.start_host(patch)
        os.kill(self.host.pid, signal.SIGTERM)
        code = self.host.wait()
        self.assertEqual(code, 3)
        self.assertFalse(marker.exists(), f'os.killpg targeted already-reaped pid: {marker.read_text() if marker.exists() else ""}')

    # review r2 (round 3) crash-only rules ---------------------------------------------------------------------------
    def test_r2_1_answer_deadline_at_agy_write_reports_outcome_unknown_and_blocks_allow(self):
        """r2 #1: once answer is sent to host, deadline/EOF reports outcome_unknown (sent, not confirmed), never
        session_ended; and pausing at _agy_write entry rechecks hung_up() so disconnected owner's Allow is not written."""
        gate_file = self.tmp / 'r2_1_pause.go'
        hit_file = self.tmp / 'r2_1_hit.flag'
        patch = (
            f"import time\n"
            f"real_write = agy_acp_host.Host._agy_write\n"
            f"def pause_allow(self, view):\n"
            f"    if b'\"selected\"' in bytes(view):\n"
            f"        open({str(hit_file)!r}, 'w').write('1')\n"
            f"        while not os.path.exists({str(gate_file)!r}):\n"
            f"            time.sleep(0.01)\n"
            f"    return real_write(self, view)\n"
            f"agy_acp_host.Host._agy_write = pause_allow\n"
        )
        snap = self.start_host(patch)
        self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
        pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
        self.tether.command({
            'req': 'c1',
            'request': {'id': 'ans1', 'op': 'answer', **self.binding(snap, pending, 'allow')},
        })
        while not hit_file.exists():
            self.assertIsNone(self.host.poll(), 'host never reached _agy_write')
            time.sleep(0.01)
        # The deadline passes now, with the host held at the write: HostClient shuts down the socket and reports
        # outcome_unknown.
        self.tether.command({'expire': 'c1', 'id': 'ans1'})
        rep = self.wait_settled('c1', 'ans1')
        self.assertEqual((rep['ok'], rep['code']), (False, 'outcome_unknown'))
        self.assertEqual((rep.get('sent'), rep.get('confirmed')), (True, False))
        # Release the paused host; _agy_write rechecks hung_up() and must not write Allow.
        gate_file.write_text('go')
        self.open_client('c2')
        after = self.req_wait('c2', 'snapshot', 's2')['result']
        self.assertEqual(len(after['pending']), 1)
        self.assertNotIn('"selected"', self.agy_log.read_text())

    def test_r2_3_kill_paths_retry_permission_error_and_keyboard_interrupt(self):
        """r2 #3: emergency and graceful group kills never give up on PermissionError or KeyboardInterrupt."""
        for name, sig_mode, err_expr in (
            ('emergency_permission_error', 'crash', "PermissionError(1, 'injected EPERM')"),
            ('emergency_keyboard_interrupt', 'crash', "KeyboardInterrupt('injected ctrl-c')"),
            ('graceful_sigkill_permission_error', 'graceful', "PermissionError(1, 'injected graceful EPERM')"),
        ):
            with self.subTest(name=name):
                if sig_mode == 'crash':
                    patch = (
                        "state = {'arm': False, 'fired': False}\n"
                        "real_hold = agy_acp_host.Host._hold\n"
                        "def boom_hold(self, frame):\n"
                        "    if state['arm']:\n"
                        "        raise RuntimeError('trigger emergency crash')\n"
                        "    return real_hold(self, frame)\n"
                        "agy_acp_host.Host._hold = boom_hold\n"
                        "real_answer = agy_acp_host.Host.answer\n"
                        "def arm_on_answer(self, *a, **kw):\n"
                        "    res = real_answer(self, *a, **kw)\n"
                        "    state['arm'] = True\n"
                        "    return res\n"
                        "agy_acp_host.Host.answer = arm_on_answer\n"
                        "real_killpg = os.killpg\n"
                        f"def fail_once(pgid, sig):\n"
                        f"    if not state['fired']:\n"
                        f"        state['fired'] = True\n"
                        f"        raise {err_expr}\n"
                        f"    return real_killpg(pgid, sig)\n"
                        "os.killpg = fail_once\n"
                    )
                    snap = self.start_host(patch)
                    self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
                    pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
                    self.pause_and_fill_agy_pipe()
                    self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
                    self.assert_crashed_cleanly(expect_no_allow=True)
                    self.assertEqual(self.wait_settled('c1', 'ans1')['code'], 'outcome_unknown')
                else:
                    patch = (
                        "state = {'fired': False}\n"
                        "real_killpg = os.killpg\n"
                        f"def fail_sigkill_once(pgid, sig):\n"
                        f"    if sig == signal.SIGKILL and not state['fired']:\n"
                        f"        state['fired'] = True\n"
                        f"        raise {err_expr}\n"
                        f"    return real_killpg(pgid, sig)\n"
                        "os.killpg = fail_sigkill_once\n"
                    )
                    self.start_host(patch)
                    os.kill(self.host.pid, signal.SIGTERM)
                    self.assert_crashed_cleanly(expect_no_allow=True)
                self.tether.stop()
                self._cleanup_procs()

    def test_r2_4_peer_pidfd_eio_at_admission_crashes_and_blocks_allow(self):
        """r2 #4: OSError(EIO) in SO_PEERPIDFD at admission crashes host; queued Allow never reaches agy."""
        patch = (
            "import errno\n"
            "real_pidfd = agy_acp_host.peer_pidfd\n"
            "real_admit = agy_acp_host.Host._admit\n"
            "state = {'admits': 0}\n"
            "def track_admit(self, sock):\n"
            "    state['admits'] += 1\n"
            "    return real_admit(self, sock)\n"
            "agy_acp_host.Host._admit = track_admit\n"
            "real_sock = None\n"
            "def wrap_pidfd(conn):\n"
            "    if state['admits'] >= 2:\n"
            "        class EioSock:\n"
            "            def getsockopt(self, lvl, opt):\n"
            "                raise OSError(errno.EIO, 'injected SO_PEERPIDFD EIO')\n"
            "        return real_pidfd(EioSock())\n"
            "    return real_pidfd(conn)\n"
            "agy_acp_host.peer_pidfd = wrap_pidfd\n"
        )
        snap = self.start_host(patch)
        self.assertTrue(self.req_wait('c1', 'prompt', 'p1', session=snap['session_id'], text='ask')['ok'])
        pending = self.wait_event('c1', lambda e: e['type'] == 'pending_added')['request']
        self.pause_and_fill_agy_pipe()
        self.req_send('c1', 'answer', 'ans1', **self.binding(snap, pending, 'allow'))
        self.req_wait('c1', 'snapshot', 's1')
        self.open_client('c2')
        self.assert_crashed_cleanly(expect_no_allow=True)
        self.assertEqual(self.wait_settled('c1', 'ans1')['code'], 'outcome_unknown')

    def test_r2_6_watchdog_event_wait_failure_crashes_and_kills_agy_group(self):
        """r2 #6: RuntimeError inside the watchdog thread's Event.wait() hits _crash() -> exit 3, agy group dead."""
        patch = (
            "import time\n"
            "agy_acp_host.WATCHDOG = 0.2\n"
            "def stall_stop(self):\n"
            "    time.sleep(3600)\n"
            "agy_acp_host.Host._stop_agy = stall_stop\n"
            "real_wait = threading.Event.wait\n"
            "def boom_wait(self, timeout=None):\n"
            "    if timeout == agy_acp_host.WATCHDOG:\n"
            "        raise RuntimeError('injected watchdog Event.wait failure')\n"
            "    return real_wait(self, timeout)\n"
            "threading.Event.wait = boom_wait\n"
        )
        snap = self.start_host(patch, hold_config=True)
        self.req_send('c1', 'set_config', 'cfg1', session=snap['session_id'], config_id='mode', value='plan')
        self.req_wait('c1', 'snapshot', 's1')
        os.kill(self.host.pid, signal.SIGTERM)
        self.assert_crashed_cleanly(expect_no_allow=True)
        self.assertEqual(self.wait_settled('c1', 'cfg1')['code'], 'session_ended')

    def test_r2_10_startup_io_error_after_agy_start_crashes_with_exit_3(self):
        """r2 #10: unexpected OSError(EIO) in waitid() during startup after agy starts hits _crash() (exit 3, not 2)."""
        patch = (
            "import errno\n"
            "fired = {'done': False}\n"
            "real_waitid = os.waitid\n"
            "def eio_once(*a, **kw):\n"
            "    if not fired['done']:\n"
            "        fired['done'] = True\n"
            "        raise OSError(errno.EIO, 'injected startup waitid EIO')\n"
            "    return real_waitid(*a, **kw)\n"
            "os.waitid = eio_once\n"
        )
        self._run_seq += 1
        self.runtime = self.tmp / f'rt{self._run_seq}'
        self.agy_log = self.tmp / f'agy{self._run_seq}.log'
        self.child_pid_file = self.tmp / f'agy{self._run_seq}.child.pid'
        self.child_pid = None
        self.tether = Tether(self)
        launcher = self.tmp / 'run_host.py'
        launcher.write_text(
            f'import sys\n'
            f'sys.path.insert(0, {str(HERE)!r})\n'
            f'import acp_jsonrpc, agy_acp_host, os, procinfo, signal, threading\n'
            f'{patch}\n'
            f'sys.exit(agy_acp_host.main())\n'
        )
        run_env = {
            **os.environ,
            'MOBILE_TMUX_HOME': str(self.tmp / 'home'),
            'FAKE_AGY_LOG': str(self.agy_log),
            'FAKE_AGY_CHILD_PID': str(self.child_pid_file),
        }
        self.host = subprocess.Popen(
            [sys.executable, str(launcher), '--cwd', str(self.work), '--pane', '%999',
             '--agy', str(self.agy), '--port', str(self.tether.port), '--tether-host', '127.0.0.1',
             '--server-script', str(FIXTURES / 'fake_tether.py'), '--runtime-dir', str(self.runtime)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=run_env,
            start_new_session=True,
        )
        self.addCleanup(self._cleanup_procs)
        self.out = Lines(self.host.stdout)
        self.agy_pid = int(self.out.wait(lambda line: 'started agy acp' in line).split('(pid ')[1].split(')')[0])
        self.agy_start = proc_start_ticks(self.agy_pid)
        self.agy_pidfd = open_pidfd(self.agy_pid)
        code = self.host.wait()
        self.out.wait_eof()
        self.assertEqual(code, 3, f'startup OSError exited {code} instead of crash exit 3; out={self.out.text()!r}')
        self.assertNotIn('Could not start:', self.out.text())
        self.assertTrue(wait_gone(self.agy_pid, pidfd=self.agy_pidfd, start_ticks=self.agy_start),
                        f'agy survived startup crash ({proc_diag(self.agy_pid)})')
        if self.child_pid_file.exists():
            cpid = int(self.child_pid_file.read_text().strip())
            self.assertTrue(wait_gone(cpid), f'child survived startup crash ({proc_diag(cpid)})')

    def _run_startup_crash_subprocess(self, patch):
        self._run_seq += 1
        self.runtime = self.tmp / f'rt{self._run_seq}'
        self.agy_log = self.tmp / f'agy{self._run_seq}.log'
        self.child_pid_file = self.tmp / f'agy{self._run_seq}.child.pid'
        self.child_pid = None
        self.tether = Tether(self)
        launcher = self.tmp / f'run_host_{self._run_seq}.py'
        launcher.write_text(
            f'import sys\n'
            f'sys.path.insert(0, {str(HERE)!r})\n'
            f'import acp_jsonrpc, agy_acp_host, os, procinfo, signal, threading\n'
            f'{patch}\n'
            f'sys.exit(agy_acp_host.main())\n'
        )
        run_env = {
            **os.environ,
            'MOBILE_TMUX_HOME': str(self.tmp / 'home'),
            'FAKE_AGY_LOG': str(self.agy_log),
            'FAKE_AGY_CHILD_PID': str(self.child_pid_file),
        }
        return subprocess.run(
            [sys.executable, str(launcher), '--cwd', str(self.work), '--pane', '%999',
             '--agy', str(self.agy), '--port', str(self.tether.port), '--tether-host', '127.0.0.1',
             '--server-script', str(FIXTURES / 'fake_tether.py'), '--runtime-dir', str(self.runtime)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=run_env,
        )

    def test_r3_2_startup_fstat_and_drain_signal_errors_crash_with_exit_3(self):
        """r3 r2 #10: unexpected fstat(stderr) and _drain_signals() EIO during start() hit _crash() (exit 3), not StartError (exit 2)."""
        cases = [
            (
                'drain_signals_eio',
                "import errno\n"
                "def boom_drain(self):\n"
                "    raise OSError(errno.EIO, 'injected wakeup drain EIO')\n"
                "agy_acp_host.Host._drain_signals = boom_drain\n",
            ),
            (
                'stderr_fstat_eio',
                "import errno\n"
                "real_fstat = os.fstat\n"
                "calls = {'n': 0}\n"
                "def boom_fstat(fd):\n"
                "    if fd > 2:\n"
                "        calls['n'] += 1\n"
                "        if calls['n'] == 1:\n"
                "            raise OSError(errno.EIO, 'injected stderr fstat EIO')\n"
                "    return real_fstat(fd)\n"
                "os.fstat = boom_fstat\n",
            ),
        ]
        for label, patch in cases:
            with self.subTest(case=label):
                proc = self._run_startup_crash_subprocess(patch)
                self.assertEqual(proc.returncode, 3,
                                 f'{label}: exited {proc.returncode} instead of 3; out={proc.stdout!r} err={proc.stderr!r}')
                self.assertNotIn('Could not start agy:', proc.stdout)
                self.assertNotIn('Traceback', proc.stderr)

    def test_r3_2_main_pane_writer_eio_exits_3_inside_crash_boundary(self):
        """r3 new #3: unexpected PaneWriter EIO while constructing Host in main() hits crash exit 3, not uncaught exit 1."""
        patch = (
            "import errno\n"
            "real_fstat = os.fstat\n"
            "def boom_stdout_fstat(fd):\n"
            "    if fd == 1:\n"
            "        raise OSError(errno.EIO, 'injected PaneWriter stdout EIO')\n"
            "    return real_fstat(fd)\n"
            "os.fstat = boom_stdout_fstat\n"
        )
        proc = self._run_startup_crash_subprocess(patch)
        self.assertEqual(proc.returncode, 3,
                         f'PaneWriter EIO exited {proc.returncode} instead of 3; out={proc.stdout!r} err={proc.stderr!r}')
        self.assertNotIn('Traceback', proc.stderr)

    def test_r3_3_emergency_kill_32_failures_logs_loudly_and_exits_3(self):
        """r3 r2 #3: after 32 consecutive killpg failures, _kill_agy_now logs CRITICAL to stderr and exits 3 without looping forever."""
        patch = (
            "import errno\n"
            "def always_eperm(pid, sig):\n"
            "    raise PermissionError(errno.EPERM, 'always EPERM')\n"
            "os.killpg = always_eperm\n"
            "real_waitid = os.waitid\n"
            "fired = {'done': False}\n"
            "def crash_once(*a, **kw):\n"
            "    if not fired['done']:\n"
            "        fired['done'] = True\n"
            "        raise OSError(errno.EIO, 'trigger crash after agy start')\n"
            "    return real_waitid(*a, **kw)\n"
            "os.waitid = crash_once\n"
        )
        proc = self._run_startup_crash_subprocess(patch)
        self.assertEqual(proc.returncode, 3,
                         f'32 EPERMs exited {proc.returncode} instead of 3; out={proc.stdout!r} err={proc.stderr!r}')
        self.assertIn('CRITICAL', proc.stderr)
        self.assertIn('32 times', proc.stderr)
        # Clean up the real fake_agy child since killpg was mocked to always raise EPERM.
        for line in proc.stdout.splitlines():
            if 'started agy acp (pid ' in line:
                pid = int(line.split('(pid ')[1].split(')')[0])
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if self.child_pid_file.exists():
            try:
                os.kill(int(self.child_pid_file.read_text().strip()), signal.SIGKILL)
            except ProcessLookupError:
                pass


if __name__ == '__main__':
    unittest.main()

import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import unittest

import acp_jsonrpc
from acp_jsonrpc import Closed, Connection, Dropped, classify


class FakePipe:
    """The agent's stdin with a set room: ``write`` takes at most ``room`` bytes, then 0 (a full pipe)."""

    def __init__(self, room=1 << 30):
        self.room = room
        self.data = bytearray()
        self.closed = False
        self.broken = False

    def write(self, view):
        if self.broken:
            raise BrokenPipeError('the agent closed its stdin')
        taken = min(len(view), self.room)
        self.data += view[:taken]
        self.room -= taken
        return taken

    def close(self):
        self.closed = True

    def read(self, count):
        """The agent reads count bytes: the pipe has that much more room."""
        self.room += count

    def frames(self):
        return [json.loads(line) for line in bytes(self.data).splitlines(keepends=True) if line.endswith(b'\n')]

    def tail(self):
        """Bytes after the last complete line."""
        return bytes(self.data).rpartition(b'\n')[2]


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def line(frame):
    return (json.dumps(frame) + '\n').encode()


class Base(unittest.TestCase):
    def setUp(self):
        self.pipe = FakePipe()
        self.clock = FakeClock()
        self.requests, self.notes, self.logs, self.closes = [], [], [], []
        self.conn = self.make()

    def make(self, **options):
        options.setdefault('on_request', lambda *a: self.requests.append(a))
        self.violations = []
        options.setdefault('on_violation', self.violations.append)
        options.setdefault('write', self.pipe.write)
        return Connection(close_writer=self.pipe.close,
                          on_notification=lambda *a: self.notes.append(a), on_close=self.closes.append,
                          log=self.logs.append, clock=self.clock, **options)

    def feed(self, frame):
        self.conn.feed(frame if isinstance(frame, bytes) else line(frame))


class ClassifyTest(unittest.TestCase):
    def test_shapes(self):
        self.assertEqual(classify({'jsonrpc': '2.0', 'id': 1, 'method': 'm'}), 'request')
        self.assertEqual(classify({'jsonrpc': '2.0', 'id': '1', 'method': 'm', 'params': {}}), 'request')
        self.assertEqual(classify({'jsonrpc': '2.0', 'method': 'm'}), 'notification')
        self.assertEqual(classify({'jsonrpc': '2.0', 'id': 1, 'result': None}), 'response')
        self.assertEqual(classify({'jsonrpc': '2.0', 'id': 1, 'error': {'code': 1, 'message': 'x'}}), 'response')

    def test_rejects_malformed(self):
        for frame in ({'id': 1, 'result': {}}, {'jsonrpc': '1.0', 'id': 1, 'result': {}},
                      {'jsonrpc': '2.0', 'id': 1, 'result': {}, 'error': {}}, {'jsonrpc': '2.0', 'id': 1},
                      {'jsonrpc': '2.0', 'id': True, 'result': {}}, {'jsonrpc': '2.0', 'id': 1.5, 'method': 'm'},
                      {'jsonrpc': '2.0', 'method': 3}, ['x'], 'x',
                      # an error that is null or not an error object is never a success
                      {'jsonrpc': '2.0', 'id': 1, 'error': None}, {'jsonrpc': '2.0', 'id': 1, 'error': {'code': 1}},
                      {'jsonrpc': '2.0', 'id': 1, 'error': {'code': True, 'message': 'x'}},
                      {'jsonrpc': '2.0', 'id': 1, 'error': 'x'}):
            self.assertIsNone(classify(frame), frame)


class ConnectionTest(Base):
    def test_agent_request_with_our_id_is_a_request_not_our_response(self):
        """agy numbers its own requests from 1, so its first request can carry the id of our pending request."""
        box = []
        frame = self.conn.submit('session/prompt', {}, lambda r, e: box.append((r, e)))
        self.assertEqual(frame.rid, 1)
        self.conn.flush()
        self.feed({'jsonrpc': '2.0', 'id': 1, 'method': 'session/request_permission', 'params': {'x': 1}})
        self.feed({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'u': 1}})
        self.feed({'jsonrpc': '2.0', 'id': 1, 'result': {'stopReason': 'end_turn'}})
        self.assertEqual(self.requests, [(1, 'session/request_permission', {'x': 1})])
        self.assertEqual(self.notes, [('session/update', {'u': 1})])
        self.assertEqual(box, [({'stopReason': 'end_turn'}, None)])

    def test_string_id_is_not_our_int_id(self):
        """Rebuild r2 finding 6: a response the connection cannot attribute ends the stream; it is never taken."""
        box = []
        self.conn.submit('m', {}, lambda r, e: box.append((r, e)))
        self.conn.flush()
        self.feed({'jsonrpc': '2.0', 'id': '1', 'result': {}})
        self.assertTrue(self.conn.closed)
        self.assertEqual(len(self.violations), 1)
        [(result, error)] = box
        self.assertIsNone(result)
        self.assertIsInstance(error, Closed)

    def test_request_error_and_respond(self):
        box = []
        self.conn.submit('session/resume', {'sessionId': 's'}, lambda r, e: box.append(e))
        self.conn.respond('1', {'outcome': {'outcome': 'cancelled'}})
        self.conn.respond(7, error={'code': acp_jsonrpc.METHOD_NOT_FOUND, 'message': 'no'})
        self.conn.flush()
        self.feed({'jsonrpc': '2.0', 'id': 1, 'error': {'code': -32002, 'message': 'x'}})
        self.assertEqual(acp_jsonrpc.RpcError(box[0]).code, -32002)
        frames = self.pipe.frames()
        self.assertEqual(frames[1], {'jsonrpc': '2.0', 'id': '1', 'result': {'outcome': {'outcome': 'cancelled'}}})
        self.assertEqual(frames[2]['error']['code'], -32601)
        self.assertNotIn('result', frames[2])

    def test_blank_lines_are_skipped(self):
        box = []
        self.conn.submit('m', {}, lambda r, e: box.append(r))
        self.conn.flush()
        self.feed(b'\n')
        self.feed(b'  \r\n')
        self.feed({'jsonrpc': '2.0', 'method': 'session/update'})
        self.feed({'jsonrpc': '2.0', 'id': 1, 'result': {}})
        self.assertEqual(box, [{}])
        self.assertEqual(self.violations, [])

    def test_a_line_that_is_not_json_ends_the_stream(self):
        """Rebuild r2 finding 6: the connection cannot say what the line was, so it does not guess."""
        box = []
        self.conn.submit('m', {}, lambda r, e: box.append(e))
        self.conn.flush()
        self.feed(b'not json\n')
        self.feed({'jsonrpc': '2.0', 'id': 1, 'result': {}})  # after the end: never taken
        self.assertTrue(self.conn.closed)
        self.assertEqual(self.violations, ['the agent sent a line that is not JSON'])
        self.assertEqual([type(e) for e in box], [Closed])

    def test_a_line_can_come_in_parts(self):
        data = line({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'u': 1}})
        for byte in data:
            self.conn.feed(bytes([byte]))
        self.assertEqual(self.notes, [('session/update', {'u': 1})])

    def test_lines_that_are_not_json_rpc_end_the_stream(self):
        """Rebuild r2 finding 6: a malformed frame, or one nested too deep, ends the stream whatever id it names."""
        nested = {'a': 1}
        for _ in range(acp_jsonrpc.MAX_DEPTH + 5):
            nested = {'a': nested}
        bad = [
            {'jsonrpc': '2.0', 'id': 1},
            {'jsonrpc': '2.0', 'id': 1, 'error': None},
            {'jsonrpc': '2.0', 'id': 1, 'result': {}, 'error': {'code': 1, 'message': 'x'}},
            {'jsonrpc': '2.0', 'id': '1', 'method': None},
            {'jsonrpc': '2.0', 'id': 'deep', 'method': 'session/request_permission', 'params': nested},
            {'jsonrpc': '2.0', 'id': 1, 'result': nested},
            b'[' * 100000 + b']' * 100000 + b'\n',
            b'7\n',
            b'[]\n',
        ]
        for frame in bad:
            with self.subTest(frame=str(frame)[:60]):
                self.pipe = FakePipe()
                self.requests, self.notes = [], []
                self.conn = self.make()
                box = []
                self.conn.submit('m', {}, lambda r, e: box.append((r, e)))
                self.conn.flush()
                self.feed(frame)
                self.assertTrue(self.conn.closed)
                self.assertEqual(len(self.violations), 1)
                [(result, error)] = box
                self.assertIsNone(result)
                self.assertIsInstance(error, Closed)
                self.assertEqual(self.requests, [])
                self.assertEqual(self.pipe.frames(), [{'jsonrpc': '2.0', 'id': 1, 'method': 'm', 'params': {}}])

    def test_a_raising_handler_propagates(self):
        """Crash-only rule: a handler that raises an unexpected exception propagates to the host crash handler."""
        def boom(*args):
            raise TypeError('unhashable type: list')
        for frame in ({'jsonrpc': '2.0', 'id': '9', 'method': 'session/request_permission', 'params': {}},
                      {'jsonrpc': '2.0', 'method': 'session/update', 'params': {}}):
            with self.subTest(frame=frame):
                self.pipe = FakePipe()
                self.conn = self.make(on_request=boom)
                self.conn._on_notification = boom
                with self.assertRaises(TypeError):
                    self.feed(frame)
                self.assertEqual(self.pipe.frames(), [])

    def test_a_raising_response_written_or_drop_callback_propagates(self):
        def boom(*args):
            raise RuntimeError('x')
        for what in ('response', 'written', 'drop'):
            with self.subTest(what=what):
                self.pipe = FakePipe()
                self.conn = self.make()
                if what == 'response':
                    self.conn.submit('m', {}, boom)
                    self.conn.flush()
                    with self.assertRaises(RuntimeError):
                        self.feed({'jsonrpc': '2.0', 'id': 1, 'result': {}})
                elif what == 'written':
                    self.conn.notify('m', {}, on_written=boom)
                    with self.assertRaises(RuntimeError):
                        self.conn.flush()
                else:
                    self.conn.notify('m', {}, check=lambda: 'no', on_drop=boom)
                    with self.assertRaises(RuntimeError):
                        self.conn.flush()

    def test_end_of_stream_fails_waiting_and_queued_frames(self):
        errors, dropped = [], []
        self.conn.submit('session/prompt', {}, lambda r, e: errors.append(e))
        self.conn.flush()
        self.pipe.room = 0
        self.conn.submit('queued', {}, lambda r, e: errors.append(e), on_drop=dropped.append)
        self.conn.feed(b'')
        self.assertEqual(self.closes, ['stream ended'])
        self.assertEqual([type(e) for e in errors], [Closed])  # the queued request gets on_drop, not a response
        self.assertEqual([type(e) for e in dropped], [Closed])
        self.assertTrue(self.pipe.closed)
        for call in (lambda: self.conn.notify('session/cancel', {}), lambda: self.conn.respond('1', {}),
                     lambda: self.conn.submit('m', {}, lambda r, e: None)):
            with self.assertRaises(Closed):
                call()

    def test_abort_fails_waiters_and_refuses_writes(self):
        errors = []
        self.conn.submit('session/prompt', {}, lambda r, e: errors.append(e))
        self.conn.flush()
        self.conn.abort('stopping agy')
        self.assertTrue(self.conn.closed)
        self.assertEqual(self.closes, ['stopping agy'])
        self.assertEqual([str(e) for e in errors], ['stopping agy'])
        with self.assertRaises(Closed):
            self.conn.notify('session/cancel', {})

    def test_close_writes_queued_frames_then_closes_the_writer(self):
        self.pipe.room = 0
        self.conn.notify('a', {})
        self.conn.close()
        with self.assertRaises(Closed):
            self.conn.notify('b', {})
        self.conn.flush()
        self.assertFalse(self.pipe.closed)
        self.pipe.read(1 << 20)
        self.conn.flush()
        self.assertEqual([f['method'] for f in self.pipe.frames()], ['a'])
        self.assertTrue(self.pipe.closed)

    def test_a_broken_pipe_ends_the_stream(self):
        self.pipe.broken = True
        errors = []
        self.conn.notify('a', {}, on_drop=errors.append)
        self.conn.flush()
        self.assertTrue(self.conn.closed)
        self.assertIn('write failed: BrokenPipeError', self.logs)
        self.assertEqual([type(e) for e in errors], [Closed])


class BoundsTest(Base):
    def test_a_line_over_the_limit_ends_the_stream(self):
        self.conn = self.make(max_line=1000)
        errors = []
        self.conn.submit('session/prompt', {}, lambda r, e: errors.append(e))
        self.conn.flush()
        self.feed({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'text': 'x' * 2000}})
        self.assertEqual(self.violations, ['a line longer than 1000 bytes'])
        self.assertIsInstance(errors[0], Closed)

    def test_a_long_line_without_its_end_ends_the_stream(self):
        self.conn = self.make(max_line=1000)
        self.conn.feed(b'x' * 1001)
        self.assertTrue(self.conn.closed)

    def test_a_peer_that_does_not_read_ends_the_stream_in_time(self):
        """A full pipe never blocks; the stream ends once the head frame has waited write_timeout."""
        self.conn = self.make(write_timeout=10)
        self.pipe.room = 100
        errors, dropped = [], []
        self.conn.submit('session/prompt', {'text': 'x' * 1000}, lambda r, e: errors.append(e))
        self.conn.notify('session/cancel', {}, on_drop=dropped.append)
        self.conn.flush()
        self.assertEqual(self.conn.deadline, 1010.0)
        self.clock.now = 1009.9
        self.conn.tick()
        self.assertFalse(self.conn.closed)
        self.clock.now = 1010.0
        self.conn.tick()
        self.assertTrue(self.conn.closed)
        self.assertEqual(errors, [])  # never written whole: the request never waited for a response
        self.assertEqual([type(e) for e in dropped], [Closed])
        self.assertIn('write failed: the agent did not read its input for 10 s', self.logs)

    def test_progress_restarts_the_stall_clock(self):
        self.conn = self.make(write_timeout=10)
        self.pipe.room = 100
        self.conn.notify('a', {'text': 'x' * 1000})
        self.conn.notify('b', {'text': 'y' * 1000})
        self.conn.flush()
        self.clock.now += 9
        self.pipe.read(2000)
        self.conn.flush()  # a finished, b started: b's own wait starts now
        self.assertEqual(self.conn.deadline, self.clock.now + 10)

    def test_too_many_queued_frames_end_the_stream(self):
        self.conn = self.make(queue_limit=3)
        self.pipe.room = 0
        for _ in range(3):
            self.conn.notify('a', {})
        with self.assertRaises(Closed):
            self.conn.notify('a', {})
        self.assertTrue(self.conn.closed)


class CommitPointTest(Base):
    """r2 findings 1, 2, 12 and r3 findings 4, 5: the write-time check, the last byte and the waiting registration."""

    def test_the_check_runs_at_write_time_and_a_refusal_writes_nothing(self):
        state = {'valid': True}
        dropped, written = [], []
        self.pipe.room = 0
        self.conn.notify('refused', {}, check=lambda: None if state['valid'] else 'it changed',
                         on_drop=dropped.append)
        self.conn.notify('good', {}, check=lambda: None, on_written=lambda: written.append('good'))
        self.conn.flush()  # the pipe is full: the head check ran, nothing was written
        state['valid'] = False  # changes before the pipe has room: the check runs again and sees it
        self.pipe.read(1 << 20)
        self.conn.flush()
        self.assertEqual([(type(e), e.reason) for e in dropped], [(Dropped, 'it changed')])
        self.assertEqual(written, ['good'])
        self.assertEqual([f['method'] for f in self.pipe.frames()], ['good'])

    def test_a_raising_check_propagates_and_writes_nothing(self):
        """Crash-only rule (r6 finding 2): a failing check propagates instead of skipping to the next frame."""
        self.conn.notify('broken', {}, check=lambda: 1 / 0)
        self.conn.notify('allow_after', {})
        with self.assertRaises(ZeroDivisionError):
            self.conn.flush()
        self.assertEqual(bytes(self.pipe.data), b'')

    def test_on_written_runs_only_after_the_last_byte(self):
        """r3 finding 4: a frame that the pipe takes in part is not yet a success."""
        written = []
        self.pipe.room = 4096
        frame = self.conn.respond('x' * 8000, {'outcome': {}}, on_written=lambda: written.append(1))
        self.conn.flush()
        self.assertTrue(frame.started)
        self.assertEqual(written, [])
        self.pipe.read(1 << 20)
        self.conn.flush()
        self.assertEqual(written, [1])

    def test_a_partial_frame_that_loses_its_authority_ends_the_stream(self):
        """r3 finding 4: a started frame is never completed after its authority is gone."""
        state = {'keep': None}
        written, dropped = [], []
        self.pipe.room = 4096
        self.conn.respond('1', {'text': 'x' * 8000}, keep=lambda: state['keep'], on_written=lambda: written.append(1),
                          on_drop=dropped.append)
        self.conn.flush()
        state['keep'] = 'its approval was withdrawn'
        self.pipe.read(1 << 20)
        self.conn.flush()
        self.assertTrue(self.conn.closed)
        self.assertEqual(written, [])
        self.assertEqual([type(e) for e in dropped], [Closed])
        self.assertEqual(self.pipe.tail()[:5], b'{"jso')  # the agent never gets the end of that line
        self.assertTrue(self.pipe.closed)
        self.assertEqual(self.violations, ['a frame in flight lost its authority (its approval was withdrawn)'])

    def test_tick_also_checks_a_started_frame(self):
        state = {'keep': None}
        self.pipe.room = 10
        self.conn.notify('a', {'text': 'x' * 100}, keep=lambda: state['keep'])
        self.conn.flush()
        state['keep'] = 'the tab is closing'
        self.conn.tick()
        self.assertTrue(self.conn.closed)

    def test_a_response_to_a_request_that_is_not_written_whole_ends_the_stream(self):
        """r3 finding 5 and rebuild r2 finding 6: a request waits for its response only after its last byte. A
        response before then cannot be attributed, so the stream ends and the request fails."""
        box = []
        self.pipe.room = 10
        dropped = []
        frame = self.conn.submit('session/set_config_option', {'value': 'x' * 100}, lambda r, e: box.append((r, e)),
                                 on_drop=dropped.append)
        self.conn.flush()
        self.assertTrue(frame.started)
        self.assertFalse(self.conn.waiting(frame.rid))
        self.feed({'jsonrpc': '2.0', 'id': frame.rid, 'result': {'early': True}})
        self.assertTrue(self.conn.closed)
        self.assertEqual(len(self.violations), 1)
        self.assertEqual(box, [])  # never a response
        self.assertEqual([type(e) for e in dropped], [Closed])

    def test_a_response_that_began_before_the_request_was_whole(self):
        """Rebuild r2 finding 4: the first byte of a response arrived while its request was still going out. The
        request is whole by the time the newline arrives, but the response did not answer the whole request."""
        box = []
        self.pipe.room = 10
        frame = self.conn.submit('session/set_config_option', {'value': 'x' * 100}, lambda r, e: box.append((r, e)))
        self.conn.flush()
        data = line({'jsonrpc': '2.0', 'id': frame.rid, 'result': {'early': True}})
        self.conn.feed(data[:5])
        self.pipe.read(1 << 20)
        self.conn.flush()
        self.assertTrue(self.conn.waiting(frame.rid))
        self.conn.feed(data[5:])
        self.assertTrue(self.conn.closed)
        self.assertEqual([(r, type(e)) for r, e in box], [(None, Closed)])

    def test_a_response_that_begins_after_the_request_is_whole_is_taken(self):
        box = []
        frame = self.conn.submit('m', {}, lambda r, e: box.append(r))
        self.conn.flush()
        data = line({'jsonrpc': '2.0', 'id': frame.rid, 'result': {'ok': 1}})
        self.conn.feed(data[:5])
        self.conn.feed(data[5:])
        self.assertEqual(box, [{'ok': 1}])

    def test_the_end_of_stream_inside_a_line(self):
        """Rebuild r2 finding 4: bytes without their newline at the end are never parsed, and they end in a
        violation: the connection cannot say whether the agent acted on them."""
        box = []
        frame = self.conn.submit('m', {}, lambda r, e: box.append((r, e)))
        self.conn.flush()
        self.conn.feed(line({'jsonrpc': '2.0', 'id': frame.rid, 'result': {}})[:-1])
        self.assertTrue(self.conn.partial)
        self.conn.feed(b'')
        self.assertEqual(self.violations, ['the agent stream ended inside a line'])
        self.assertEqual([(r, type(e)) for r, e in box], [(None, Closed)])

    def test_a_forgotten_request_answered_late(self):
        frame = self.conn.submit('m', {}, lambda r, e: None)
        self.conn.flush()
        self.conn.forget(frame.rid)
        self.feed({'jsonrpc': '2.0', 'id': frame.rid, 'result': {}})
        self.assertTrue(self.conn.closed)
        self.assertEqual(len(self.violations), 1)

    def test_a_dropped_request_never_gets_a_response(self):
        box, dropped = [], []
        frame = self.conn.submit('m', {}, lambda r, e: box.append(r), check=lambda: 'no', on_drop=dropped.append)
        self.conn.flush()
        self.feed({'jsonrpc': '2.0', 'id': frame.rid, 'result': {}})
        self.assertEqual(box, [])
        self.assertEqual(len(dropped), 1)

    def test_no_byte_after_the_stream_ends(self):
        self.pipe.room = 0
        dropped = []
        self.conn.notify('session/cancel', {}, on_drop=dropped.append)
        self.conn.flush()
        self.conn.abort('agy stopped')
        self.pipe.read(1 << 20)
        self.conn.flush()
        self.assertEqual(bytes(self.pipe.data), b'')
        self.assertEqual([str(e) for e in dropped], ['agy stopped'])

    def test_a_check_that_ends_the_stream_writes_nothing(self):
        dropped = []
        self.conn.notify('a', {}, check=lambda: self.conn.abort('lost during the check'), on_drop=dropped.append)
        self.conn.flush()
        self.assertEqual(bytes(self.pipe.data), b'')
        self.assertEqual([str(e) for e in dropped], ['lost during the check'])

    def test_each_frame_ends_once(self):
        calls = []
        self.conn.notify('a', {}, on_written=lambda: calls.append('written'), on_drop=lambda e: calls.append('drop'))
        self.conn.flush()
        self.conn.abort('later')
        self.assertEqual(calls, ['written'])



class AtomicFrameTest(Base):
    """Rebuild r1 findings 2, 6, 7: a frame that carries authority goes whole in one write, or never; the deadline is
    applied before a write; a caller that gives up is forgotten; a held flush writes nothing."""

    def test_an_atomic_frame_over_pipe_buf_is_refused_when_queued(self):
        with self.assertRaises(acp_jsonrpc.TooLarge):
            self.conn.respond('r' * 5000, {'outcome': {'outcome': 'selected', 'optionId': 'allow'}}, atomic=True)
        with self.assertRaises(acp_jsonrpc.TooLarge):
            self.conn.notify('session/cancel', {'sessionId': 's' * 5000}, atomic=True)
        self.assertEqual(self.conn.wants_write, False)
        self.assertFalse(self.conn.closed)
        frame = self.conn.notify('session/cancel', {'sessionId': 's' * 4000}, atomic=True)  # at most PIPE_BUF: kept
        self.assertLessEqual(len(frame.data), acp_jsonrpc.PIPE_BUF)

    def test_a_partial_write_of_an_atomic_frame_ends_the_stream(self):
        """A write function that is not a nonblocking pipe could take a part; the frame must then never complete."""
        self.pipe.room = 10
        dropped = []
        self.conn.respond('1', {'outcome': {'outcome': 'selected', 'optionId': 'allow'}}, atomic=True,
                          on_drop=dropped.append)
        self.conn.flush()
        self.assertTrue(self.conn.closed)
        self.assertEqual([type(e) for e in dropped], [Closed])
        self.pipe.read(1 << 20)
        self.conn.flush()
        self.assertEqual(len(self.pipe.data), 10)  # not one byte more

    def test_an_atomic_frame_waits_whole_when_the_pipe_is_full(self):
        self.pipe.room = 0
        written = []
        self.conn.respond('1', {}, atomic=True, on_written=lambda: written.append(1))
        self.conn.flush()
        self.assertEqual(written, [])
        self.assertIsNotNone(self.conn.deadline)
        self.pipe.read(1 << 20)
        self.conn.flush()
        self.assertEqual(written, [1])
        self.assertIsNone(self.conn.deadline)

    def test_the_deadline_is_applied_before_the_write(self):
        for atomic in (True, False):
            with self.subTest(atomic=atomic):
                self.pipe, self.closes = FakePipe(room=0), []
                self.conn = self.make()
                dropped = []
                self.conn.respond('1', {'outcome': {'outcome': 'selected', 'optionId': 'allow'}}, atomic=atomic,
                                  on_drop=dropped.append)
                self.conn.flush()
                self.clock.now += acp_jsonrpc.WRITE_TIMEOUT + 1
                self.pipe.read(1 << 20)  # room comes back after the deadline
                self.conn.flush()  # flush alone, with no tick first
                self.assertEqual(bytes(self.pipe.data), b'')
                self.assertTrue(self.conn.closed)
                self.assertEqual([type(e) for e in dropped], [Closed])

    def test_a_held_flush_writes_nothing_and_starts_the_deadline(self):
        holds = []
        self.conn.notify('a', {})
        self.conn.flush(hold=lambda frame: holds.append(frame.rid) or True)
        self.assertEqual(bytes(self.pipe.data), b'')
        self.assertEqual(holds, [None])  # a notification has no id
        self.assertIsNotNone(self.conn.deadline)
        self.clock.now += acp_jsonrpc.WRITE_TIMEOUT
        self.conn.flush(hold=lambda frame: True)  # held for the whole deadline: the stream ends, it never spins
        self.assertTrue(self.conn.closed)
        self.conn = self.make()
        self.conn.notify('b', {})
        self.conn.flush(hold=lambda frame: False)
        self.assertEqual([f['method'] for f in self.pipe.frames()], ['b'])

    def test_a_hold_check_that_fails_propagates(self):
        """Crash-only rule (r6 finding 2): a failing hold check propagates instead of delaying one pump."""
        self.conn.notify('a', {})
        with self.assertRaises(ZeroDivisionError):
            self.conn.flush(hold=lambda frame: 1 / 0)
        self.assertEqual(bytes(self.pipe.data), b'')

    def test_forget_drops_the_waiting_callback(self):
        answers = []
        frame = self.conn.submit('m', {}, lambda r, e: answers.append((r, e)))
        self.conn.flush()
        self.assertTrue(self.conn.waiting(frame.rid))
        self.conn.forget(frame.rid)
        self.assertFalse(self.conn.waiting(frame.rid))
        self.feed({'jsonrpc': '2.0', 'id': frame.rid, 'result': {}})
        self.assertEqual(answers, [])

    def test_owners_names_the_queued_frames(self):
        self.pipe.room = 0
        self.conn.notify('a', {}, owner='x')
        self.conn.notify('b', {})
        self.conn.notify('c', {}, owner='y')
        self.assertEqual(self.conn.owners(), {'x', 'y'})
        self.pipe.read(1 << 20)
        self.conn.flush()
        self.assertEqual(self.conn.owners(), set())


class ReservedTailTest(Base):
    """Rebuild r2 finding 2: a frame cut short never leaves a whole JSON value in the pipe."""

    def test_the_last_two_bytes_go_in_one_write(self):
        class Pipe(FakePipe):
            """pipe(7): with O_NONBLOCK, a write of at most PIPE_BUF bytes goes whole or not at all."""
            def write(self, view):
                if len(view) <= acp_jsonrpc.PIPE_BUF and len(view) > self.room:
                    return 0
                return super().write(view)
        for missing in (1, 2, 3):
            with self.subTest(missing=missing):
                self.pipe = Pipe()
                self.conn = self.make()
                data = acp_jsonrpc.encode({'jsonrpc': '2.0', 'id': 1, 'method': 'session/prompt', 'params': {'text': 'x' * 9000}})
                self.pipe.room = len(data) - missing
                self.conn.submit('session/prompt', {'text': 'x' * 9000}, lambda r, e: None)
                self.conn.flush()
                self.assertEqual(len(self.pipe.data), len(data) - max(missing, 2))
                with self.assertRaises(ValueError):
                    json.loads(bytes(self.pipe.data))
                self.conn.abort('the tab closed')
                with self.assertRaises(ValueError):
                    json.loads(bytes(self.pipe.data))

    def test_a_pipe_that_takes_one_byte_of_the_tail(self):
        class OneByte(FakePipe):
            def write(self, view):
                return super().write(view[:1] if len(view) == 2 else view)
        self.pipe = OneByte()
        self.conn = self.make()
        self.conn.notify('m', {})
        self.conn.flush()
        self.assertTrue(self.conn.closed)
        self.assertEqual(len(self.violations), 1)

    def test_an_atomic_frame_still_goes_in_one_write(self):
        writes = []
        self.conn = self.make(write=lambda view: writes.append(len(view)) or len(view))
        self.conn.notify('m', {}, atomic=True)
        self.conn.flush()
        self.assertEqual(len(writes), 1)


class HoldTest(Base):
    def test_a_check_that_says_hold_keeps_the_frame(self):
        answers = [acp_jsonrpc.HOLD, None]
        dropped, written = [], []
        self.conn.notify('m', {}, check=lambda: answers.pop(0), on_drop=dropped.append,
                         on_written=lambda: written.append(1))
        self.conn.flush()
        self.assertTrue(self.conn.held)
        self.assertEqual((dropped, written, bytes(self.pipe.data)), ([], [], b''))
        self.conn.flush()
        self.assertFalse(self.conn.held)
        self.assertEqual(written, [1])

    def test_a_held_frame_still_has_its_deadline(self):
        self.conn = self.make(write_timeout=10)
        self.conn.notify('m', {}, check=lambda: acp_jsonrpc.HOLD)
        self.conn.flush()
        self.clock.now += 10
        self.conn.tick()
        self.assertTrue(self.conn.closed)
        self.assertEqual(self.violations, [])  # nothing went out: a plain end, not a violation


class StrictAndDeadlineTest(Base):
    """Rebuild review r3 (classes 2, 5, 6): partial outgoing end, deadline after check/keep, strict JSON decoding."""

    def test_eof_or_abort_with_a_started_frame_is_a_violation(self):
        for how in ('eof', 'abort-outgoing', 'abort-incoming'):
            with self.subTest(how=how):
                self.pipe = FakePipe(room=10)
                self.conn = self.make()
                dropped = []
                if how == 'abort-incoming':
                    self.conn.feed(b'{"jsonrpc":"2.0"')
                    self.conn.abort('agy exited')
                else:
                    self.conn.submit('session/prompt', {'text': 'x' * 100}, lambda r, e: None,
                                     on_drop=dropped.append)
                    self.conn.notify('session/set_config_option', {'configId': 'mode', 'value': 'plan'},
                                     on_drop=dropped.append)
                    self.conn.flush()
                    self.assertTrue(self.conn._queue[0].started)
                    if how == 'eof':
                        self.conn.feed(b'')
                    else:
                        self.conn.abort('agy exited')
                    self.assertEqual([type(e) for e in dropped], [Closed, Closed])
                self.assertTrue(self.conn.closed)
                self.assertEqual(len(self.violations), 1)

    def test_deadline_crossed_during_check_writes_nothing(self):
        self.pipe = FakePipe(room=0)
        self.conn = self.make(write_timeout=10)
        dropped = []
        slow = {'on': False}

        def check():
            if slow['on']:
                self.clock.now += 0.1
            return None

        self.conn.respond('1', {'outcome': {'outcome': 'selected', 'optionId': 'allow'}},
                          check=check, on_drop=dropped.append, atomic=True)
        self.conn.flush()  # starts the 10 s deadline at 1000.0
        self.clock.now = 1009.99
        slow['on'] = True
        self.pipe.read(1 << 20)
        self.conn.flush()
        self.assertEqual(bytes(self.pipe.data), b'')
        self.assertTrue(self.conn.closed)
        self.assertEqual([type(e) for e in dropped], [Closed])

    def test_deadline_crossed_during_keep_writes_nothing_more(self):
        self.pipe = FakePipe(room=20)
        self.conn = self.make(write_timeout=10)
        dropped = []
        slow = {'on': False}

        def keep():
            if slow['on']:
                self.clock.now += 0.1
            return None

        self.conn.submit('session/prompt', {'text': 'x' * 200}, lambda r, e: None,
                         keep=keep, on_drop=dropped.append)
        self.conn.flush()
        self.assertEqual(len(self.pipe.data), 20)
        self.clock.now = 1009.99
        slow['on'] = True
        self.pipe.read(1 << 20)
        self.conn.flush()
        self.assertEqual(len(self.pipe.data), 20)
        self.assertTrue(self.conn.closed)
        self.assertEqual(len(self.violations), 1)
        self.assertEqual([type(e) for e in dropped], [Closed])

    def test_tick_expires_a_held_started_frame(self):
        self.pipe = FakePipe(room=20)
        self.conn = self.make(write_timeout=10)
        hold = {'on': False}
        self.conn.submit('session/prompt', {'text': 'x' * 200}, lambda r, e: None,
                         keep=lambda: acp_jsonrpc.HOLD if hold['on'] else None)
        self.conn.flush()
        hold['on'] = True
        self.clock.now += 10
        self.conn.tick()
        self.assertTrue(self.conn.closed)
        self.assertEqual(len(self.violations), 1)

    def test_duplicate_keys_and_non_standard_constants_end_the_stream(self):
        bad = {
            'duplicate numeric-string id':
                b'{"jsonrpc":"2.0","id":"1","id":"2","method":"session/request_permission","params":{}}\n',
            'duplicate alphabetic id':
                b'{"jsonrpc":"2.0","id":"alpha","id":"beta","method":"session/request_permission","params":{}}\n',
            'duplicate nested key':
                b'{"jsonrpc":"2.0","id":"9","method":"session/request_permission",'
                b'"params":{"toolCall":{"toolCallId":"a","toolCallId":"b"}}}\n',
            'NaN in params':
                b'{"jsonrpc":"2.0","method":"session/update","params":{"x":NaN}}\n',
            'Infinity in params':
                b'{"jsonrpc":"2.0","method":"session/update","params":{"x":Infinity}}\n',
            '-Infinity in result':
                b'{"jsonrpc":"2.0","id":1,"result":{"x":-Infinity}}\n',
            'overflowing positive float':
                b'{"jsonrpc":"2.0","method":"session/update","params":{"x":1e400}}\n',
            'overflowing negative float':
                b'{"jsonrpc":"2.0","id":1,"result":{"x":-1e999}}\n',
        }
        for name, raw in bad.items():
            with self.subTest(name=name):
                self.pipe = FakePipe()
                self.requests, self.notes = [], []
                self.conn = self.make()
                box = []
                self.conn.submit('m', {}, lambda r, e: box.append((r, e)))
                self.conn.flush()
                self.conn.feed(raw)
                self.assertTrue(self.conn.closed)
                self.assertEqual(self.violations, ['the agent sent a line that is not JSON'])
                self.assertEqual(self.requests, [])
                self.assertEqual(self.notes, [])
                self.assertEqual([(r, type(e)) for r, e in box], [(None, Closed)])


if __name__ == '__main__':
    unittest.main()

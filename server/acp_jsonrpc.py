"""NDJSON JSON-RPC 2.0 over a pair of byte streams, for the Agent Client Protocol (ACP v1).

One JSON object per line. Both sides send requests, so a frame is classified by its shape, never by its id:
- ``method`` and ``id``: a request from the agent. Its id is in the agent's own id space and can equal one of ours.
- ``method`` and no ``id``: a notification.
- ``id`` and ``result`` or a valid ``error`` object, and no ``method``: a response to one of our requests.

Fail closed (rebuild review r2): when the connection cannot prove the protocol state, it calls
``on_violation(reason)`` and then ends the stream. The host then ends the agent session. It never guesses. A violation:
- a line that is not strict JSON (including repeated object keys, ``NaN``, ``Infinity``), nested deeper than
  ``MAX_DEPTH``, longer than ``max_line``, or not JSON-RPC 2.0;
- a response that it cannot attribute: an id that is not ours, a request that is not waiting, or a request that was
  not fully written when the first byte of the response arrived (``_written_max`` at that byte);
- the end of the stream inside a line in either direction (partial incoming buffer or started outgoing frame);
- a frame that started to go out and cannot be completed: its ``keep`` refused, a write failed, its deadline passed,
  or an atomic frame or the reserved tail went out in part.
Blank lines are skipped.

The connection has no threads and never blocks. One event loop owns it and drives it:
- ``feed(data)`` hands it bytes read from the agent (``b''`` at the end of the stream);
- ``flush()`` writes queued frames through ``write(view)``, a nonblocking write that returns the bytes taken;
- ``tick()`` ends the stream when the head frame has waited longer than ``write_timeout`` (one stall policy).
  ``flush()`` applies the same deadline before and after ``check``/``keep``, so a frame that waited too long (even
  during a slow check) is never written late.
- ``flush(hold)`` asks ``hold(frame)`` before each write; a truthy answer stops the flush. A ``check`` or ``keep``
  that returns ``HOLD`` stops it too: the loop has input to read first (see agy_acp_host). ``held`` then says so.
  The head frame's deadline still runs while it is held.

Each frame ends in exactly one of ``on_written`` (after its last byte) or ``on_drop(error)`` (never complete).
- ``check()`` decides whether a frame may start. It runs at write time, just before the first byte; a truthy reason
  drops the frame with ``Dropped(reason)`` and nothing of it is written.
- ``keep()`` decides whether a frame that has started may continue. It runs before each later part of the frame and
  at every ``tick``. A truthy reason is a violation: a partial line must never be completed after its authority is
  gone, so the session ends.
- A frame that is not atomic goes out in parts, but its last two bytes (the closing ``}`` and the newline) go in one
  final write of 2 bytes, which a pipe takes whole or not at all. So a frame cut short never leaves a whole JSON
  value in the pipe.
- A request waits for its response only once its last byte is written. A response to it before then is a violation.
- An ``atomic`` frame goes to the pipe in one write of at most PIPE_BUF (4096) bytes, or not at all. pipe(7): with
  O_NONBLOCK and n <= PIPE_BUF, write(2) writes all n bytes or fails with EAGAIN. A larger atomic frame raises
  TooLarge when it is queued, and a write that takes only a part of it ends the stream. So a frame that carries
  authority never exists half written.
- Crash-only rule: unexpected exceptions in callbacks or checks (``hold``, ``check``, ``keep``, ``on_written``,
  ``on_drop``, ``on_request``, ``on_notification``, ``on_response``, ``on_violation``, ``on_close``) are never
  swallowed here; they propagate to the host's crash handler, which kills the agent process group and calls ``os._exit``.
"""
import collections
import contextlib
import json
import math
import select
import time

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

MAX_LINE = 16 << 20
MAX_DEPTH = 64
WRITE_TIMEOUT = 10.0
QUEUE_LIMIT = 1000
PIPE_BUF = select.PIPE_BUF  # 4096 on Linux
TAIL = 2  # the closing brace and the newline of every frame: they go to the pipe in one write
HOLD = type('Hold', (), {'__repr__': lambda self: 'HOLD', '__bool__': lambda self: True})()
"""A check or keep answer: write nothing now and keep the frame; the loop reads its input first."""


class RpcError(Exception):
    """The peer answered a request with a JSON-RPC error."""

    def __init__(self, error):
        self.error = error if isinstance(error, dict) else {'code': None, 'message': repr(error)}
        self.code = self.error.get('code')
        super().__init__(f"{self.code}: {self.error.get('message')}")


class Closed(Exception):
    """The stream ended, or a frame could not be written."""


class Dropped(Closed):
    """The frame was not written: its check refused it at write time. ``reason`` is what the check returned."""

    def __init__(self, reason):
        super().__init__(str(reason))
        self.reason = reason


class TooLarge(ValueError):
    """An atomic frame is longer than PIPE_BUF bytes, so no single pipe write can carry it whole."""


def encode(frame):
    """The bytes that go to the pipe for one frame."""
    return (json.dumps(frame, separators=(',', ':'), allow_nan=False) + '\n').encode()


def _reject_constant(token):
    raise ValueError(f'non-JSON constant {token!r}')


def _strict_float(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f'non-finite JSON number {token!r}')
    return value


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f'duplicate JSON key {key!r}')
        obj[key] = value
    return obj


def decode(raw):
    """Decode one strict JSON value: no NaN/Infinity, no overflowing floats, and no repeated object keys at any depth."""
    return json.loads(raw, parse_constant=_reject_constant, parse_float=_strict_float,
                      object_pairs_hook=_unique_object)


def response_frame(rid, result=None, error=None):
    frame = {'jsonrpc': '2.0', 'id': rid}
    if error is not None:
        frame['error'] = error
    else:
        frame['result'] = result if result is not None else {}
    return frame


def is_id(value):
    """A JSON-RPC id that this client accepts: an int (not a bool) or a string."""
    return (isinstance(value, int) and not isinstance(value, bool)) or isinstance(value, str)


def valid_error(error):
    """A JSON-RPC error object: an int code (not a bool) and a string message."""
    return (isinstance(error, dict) and isinstance(error.get('code'), int) and not isinstance(error.get('code'), bool)
            and isinstance(error.get('message'), str))


def depth_ok(value, limit=MAX_DEPTH):
    """True when no list or object in value is nested deeper than limit. Iterative, so a deep value cannot crash it."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            children = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        if depth > limit:
            return False
        stack.extend((child, depth + 1) for child in children)
    return True


def classify(frame):
    """Return 'request', 'notification', 'response' or None for one decoded frame."""
    if not isinstance(frame, dict) or frame.get('jsonrpc') != '2.0':
        return None
    method = frame.get('method')
    if method is not None:
        if not isinstance(method, str):
            return None
        if 'id' in frame:
            return 'request' if is_id(frame['id']) else None
        return 'notification'
    if 'method' in frame or 'id' not in frame or not is_id(frame['id']):
        return None
    if 'result' in frame and 'error' not in frame:
        return 'response'
    if 'error' in frame and 'result' not in frame and valid_error(frame['error']):
        return 'response'
    return None


class Frame:
    """One queued frame. ``rid`` is set for our requests. ``sent`` counts the bytes written so far."""
    __slots__ = ('data', 'rid', 'on_response', 'check', 'keep', 'on_written', 'on_drop', 'sent', 'done', 'atomic',
                 'owner')

    def __init__(self, data, rid, on_response, check, keep, on_written, on_drop, atomic=False, owner=None):
        self.data = data
        self.atomic = atomic
        self.owner = owner  # whose authority the frame carries; the host checks owners before it writes
        self.rid = rid
        self.on_response = on_response
        self.check = check
        self.keep = keep
        self.on_written = on_written
        self.on_drop = on_drop
        self.sent = 0
        self.done = False

    @property
    def started(self):
        return self.sent > 0


class Connection:
    """Send requests, notifications and responses; dispatch what the peer sends. Driven by one event loop.

    Callbacks: ``on_request(id, method, params)``, ``on_notification(method, params)``, ``on_close(reason)`` (once).
    ``write(view)`` returns the bytes written, 0 when the pipe is full, and raises OSError when the pipe is gone.
    ``close_writer()`` closes our side of the stream; it is called once.
    """

    def __init__(self, *, write, close_writer=lambda: None, on_request, on_notification, on_close=lambda reason: None,
                 on_violation=lambda reason: None, log=lambda line: None, clock=time.monotonic,
                 max_line=MAX_LINE, write_timeout=WRITE_TIMEOUT, queue_limit=QUEUE_LIMIT, write_guard=None):
        self._write = write
        self._close_writer = close_writer
        self._on_request = on_request
        self._on_notification = on_notification
        self._on_close = on_close
        self._on_violation = on_violation
        self._log = log
        self._clock = clock
        self._max_line = max_line
        self._write_timeout = write_timeout
        self._queue_limit = queue_limit
        self._write_guard = write_guard if write_guard is not None else (lambda _frame: contextlib.nullcontext())
        self._queue = collections.deque()
        self._head_since = None  # when the head frame first could not be written whole
        self._next = 0
        self._waiting = {}
        self._buffer = bytearray()
        self._written_max = 0  # the highest id of a request written whole
        self._line_stamp = 0  # _written_max when the first byte of the line in _buffer arrived
        self.violation = None  # why the stream ended in a violation, or None
        self.held = False  # the last flush stopped because a check or keep said HOLD
        self._broken = False
        self._closing = False
        self._writer_closed = False
        self.reason = None

    @property
    def closed(self):
        return self._broken

    @property
    def partial(self):
        """True while a part of a line from the agent waits for its newline."""
        return bool(self._buffer)

    @property
    def wants_write(self):
        """True while frames wait for the pipe: the loop then waits for the pipe to take bytes."""
        return not self._broken and bool(self._queue)

    @property
    def deadline(self):
        """When ``tick`` will end the stream if the head frame still waits, or None."""
        return None if self._head_since is None else self._head_since + self._write_timeout

    def waiting(self, rid):
        return rid in self._waiting

    def forget(self, rid):
        """Stop waiting for the response to request rid. A late response is then a violation."""
        self._waiting.pop(rid, None)

    def owners(self):
        """The owners of the frames that wait to be written."""
        return {frame.owner for frame in self._queue if frame.owner is not None}

    def drop_owned(self, owner, reason):
        """Drop now every frame of ``owner`` that has not started, with ``Dropped(reason)``. A started frame stays: its
        ``keep`` decides before its next part."""
        mine = [frame for frame in self._queue if frame.owner is owner and not frame.started]
        if not mine:
            return
        if self._queue[0] in mine:
            self._head_since = None
        self._queue = collections.deque(frame for frame in self._queue if frame not in mine)
        for frame in mine:
            self._finish(frame, Dropped(reason))

    def drop_frame(self, frame, reason):
        """Drop ``frame`` now with ``Dropped(reason)`` if it is still queued and has not started."""
        if frame is None or frame.started or frame.done:
            return False
        try:
            index = self._queue.index(frame)
        except ValueError:
            return False
        if index == 0:
            self._head_since = None
        del self._queue[index]
        self._finish(frame, Dropped(reason))
        return True

    # sending -------------------------------------------------------------------------------------------------------
    def _enqueue(self, frame, rid=None, on_response=None, check=None, keep=None, on_written=None, on_drop=None,
                 atomic=False, owner=None):
        if self._broken or self._closing:
            raise Closed('connection closed')
        data = encode(frame)
        if atomic and len(data) > PIPE_BUF:
            raise TooLarge(f'{len(data)} bytes, more than {PIPE_BUF}')
        if len(self._queue) >= self._queue_limit:
            self._end(f'more than {self._queue_limit} frames wait for the agent')
            raise Closed('connection closed')
        item = Frame(data, rid, on_response, check, keep, on_written, on_drop, atomic, owner)
        self._queue.append(item)
        return item

    def submit(self, method, params, on_response, **hooks):
        """Queue a request. Returns its Frame (``frame.rid`` is its id). ``on_response(result, error)`` runs once,
        and only after the whole frame was written: with the response, or with Closed when the stream ends first.
        ``error`` is otherwise the JSON-RPC error object. A dropped request gets ``on_drop`` and no response."""
        self._next += 1
        rid = self._next
        return self._enqueue({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params}, rid, on_response,
                             **hooks)

    def notify(self, method, params, **hooks):
        return self._enqueue({'jsonrpc': '2.0', 'method': method, 'params': params}, **hooks)

    def respond(self, rid, result=None, error=None, **hooks):
        """Queue the answer to an agent request. Exactly one of result and error."""
        return self._enqueue(response_frame(rid, result, error), **hooks)

    def flush(self, hold=None):
        """Write queued frames until the pipe is full, the queue is empty, or ``hold(frame)`` says to stop. Never blocks.

        The deadline is applied first: a head frame that has waited ``write_timeout`` ends the stream unwritten."""
        self.held = False
        while self._queue and not self._broken:
            if self._expired():
                return
            frame = self._queue[0]
            if hold is not None and hold(frame):
                self._wait()
                return
            drop_reason = None
            write_error = None
            violation = None
            finished_frame = False
            with self._write_guard(frame):
                if not frame.started:
                    reason = frame.check() if frame.check is not None else None
                    if self._broken:  # the check itself ended the stream (it may run peer checks and signals)
                        return
                    if frame.done:  # the check refused the frame's owner, and drop_owned took the frame from the queue
                        continue
                    if reason is HOLD:
                        self.held = True
                        self._wait()
                        return
                    if reason:
                        self._queue.popleft()
                        self._head_since = None
                        drop_reason = reason
                elif not self._may_continue(frame):
                    return
                if drop_reason is None:
                    if self._expired():  # check/keep (peer verification) can take time; never write past the deadline
                        return
                    size = len(frame.data)
                    end = size if frame.atomic or frame.sent >= size - TAIL else size - TAIL
                    try:
                        written = self._write(memoryview(frame.data)[frame.sent:end])
                    except (BrokenPipeError, ConnectionResetError) as exc:
                        write_error = exc
                    else:
                        written = written or 0
                        if frame.atomic and written not in (0, size):
                            violation = f'the pipe took {written} of {size} bytes of a frame that must go whole'
                        elif end == size and not frame.atomic and written not in (0, size - frame.sent):
                            violation = f'the pipe took {written} of the last {size - frame.sent} bytes of a frame'
                        else:
                            frame.sent += written
                            if frame.sent < size:
                                self._wait()
                                if written:
                                    continue  # the next part, after its keep check; a full pipe then takes 0 bytes
                                return
                            self._queue.popleft()
                            self._head_since = None
                            if frame.rid is not None:
                                self._waiting[frame.rid] = frame.on_response
                                self._written_max = max(self._written_max, frame.rid)
                            finished_frame = True
            if drop_reason is not None:
                self._finish(frame, Dropped(drop_reason))
                continue
            if write_error is not None:
                self._log(f'write failed: {type(write_error).__name__}')
                self._end(f'the agent stream is closed ({type(write_error).__name__})')
                return
            if violation is not None:
                self._violate(violation)
                return
            if finished_frame:
                self._finish(frame, None)
        if not self._queue and self._closing:
            self._shut_writer()

    def _wait(self):
        """The head frame waits: its deadline runs from now if it was not running."""
        if self._head_since is None:
            self._head_since = self._clock()

    def tick(self):
        """Apply the stall policy and re-check a frame in flight. Call it on every loop step, before ``flush``."""
        if self._broken or not self._queue:
            return
        frame = self._queue[0]
        if frame.started:
            self._may_continue(frame)
        if not self._broken:
            self._expired()

    recheck = tick

    def _expired(self):
        """End the stream when the head frame has waited write_timeout. True when the stream ended."""
        if self._head_since is not None and self._clock() - self._head_since >= self._write_timeout:
            reason = f'the agent did not read its input for {self._write_timeout:g} s'
            self._log(f'write failed: {reason}')
            self._end(reason)
            return True
        return False

    def _may_continue(self, frame):
        reason = frame.keep() if frame.keep is not None else None
        if reason is HOLD:
            self.held = True
            return False
        if reason:
            self._violate(f'a frame in flight lost its authority ({reason})')
            return False
        return True

    def _finish(self, frame, error):
        if frame.done:
            return
        frame.done = True
        if error is None:
            if frame.on_written is not None:
                frame.on_written()
        elif frame.on_drop is not None:
            frame.on_drop(error)

    def close(self):
        """Write what is queued, then close our side. The reader ends when the peer closes its side."""
        self._closing = True
        if not self._queue:
            self._shut_writer()

    def abort(self, reason='aborted'):
        """End the stream now: drop queued frames, fail every waiting request, run on_close."""
        self._end(reason)

    def _shut_writer(self):
        if not self._writer_closed:
            self._writer_closed = True
            self._close_writer()

    # receiving -----------------------------------------------------------------------------------------------------
    def feed(self, data):
        """Bytes read from the agent; ``b''`` when its stream ended."""
        if self._broken:
            return
        if not data:
            self._end('stream ended')
            return
        if not self._buffer:
            self._line_stamp = self._written_max
        self._buffer += data
        while not self._broken:
            index = self._buffer.find(b'\n')
            if index < 0:
                if len(self._buffer) > self._max_line:
                    self._too_long()
                return
            if index + 1 > self._max_line:
                self._too_long()
                return
            line = bytes(self._buffer[:index + 1])
            del self._buffer[:index + 1]
            stamp, self._line_stamp = self._line_stamp, self._written_max  # a later line started in this read
            self._handle_line(line, stamp)

    def _too_long(self):
        self._violate(f'a line longer than {self._max_line} bytes')

    def _handle_line(self, raw, stamp=None):
        """One line. ``stamp``: the highest request id that was written whole when the line's first byte arrived."""
        line = raw.strip()
        if not line or self._broken:
            return
        try:
            frame = decode(line)
        except (ValueError, RecursionError):
            self._violate('the agent sent a line that is not JSON')
            return
        if not depth_ok(frame):
            self._violate(f'the agent sent a frame nested deeper than {MAX_DEPTH}')
            return
        kind = classify(frame)
        if kind == 'response':
            rid = frame['id']
            if stamp is not None and isinstance(rid, int) and rid > stamp:
                callback = None  # the response began before its request was written whole
            else:
                callback = self._take(rid)
            if callback is None:
                self._violate(f'the agent answered a request it had not read whole, or not at all (id {rid!r:.40})')
                return
            callback(frame.get('result'), frame.get('error'))
        elif kind == 'request':
            self._on_request(frame['id'], frame['method'], frame.get('params'))
        elif kind == 'notification':
            self._on_notification(frame['method'], frame.get('params'))
        else:
            self._violate('the agent sent a frame that is not JSON-RPC 2.0')

    def _take(self, rid):
        """The callback of a fully written request with this id, removed; None for any other id."""
        if not (isinstance(rid, int) and not isinstance(rid, bool)):
            return None
        return self._waiting.pop(rid, None)

    def _violate(self, reason):
        """The protocol state cannot be proved: tell the owner first (it ends the session), then end the stream."""
        if self._broken:
            return
        self._log(f'closed the stream, the protocol state is unknown: {reason}')
        self.violation = reason
        self._on_violation(reason)
        self._end(reason)

    def _end(self, reason):
        if self._broken:
            return
        if self.violation is None:
            if self._buffer.strip():
                self._violate('the agent stream ended inside a line')
                return
            if self._queue and self._queue[0].started:
                self._violate(f'{reason}, inside a frame')
                return
        self._broken = True
        self.reason = reason
        self._head_since = None
        queued, self._queue = list(self._queue), collections.deque()
        waiting, self._waiting = self._waiting, {}
        self._shut_writer()
        for frame in queued:
            self._finish(frame, Closed(reason))
        for callback in waiting.values():
            callback(None, Closed(reason))
        self._on_close(reason)

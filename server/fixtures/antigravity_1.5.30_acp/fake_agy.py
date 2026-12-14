"""A stand-in for `agy acp` 1.5.30 that answers from the captured frames in this folder.

Tests start it as the host's agy. Prompt text picks a script:
- `say TEXT`: one agent_message_chunk, then end_turn.
- `ask`: a run_command tool call and a session/request_permission (the captured frame, with a new string id).
  allow → the tool completes; deny → the tool fails; cancelled → stopReason cancelled.
- `wait`: a turn that ends only on session/cancel.
- `run CODE`: run `python3 -c CODE` as a child of this agent (like a command agy runs), reply with its output.
- `fs`: send fs/read_text_file to the client and reply with the error code it got back.
- `bad-permission`: a request_permission without options; reply with the error code it got back.
- `exit`: exit at once, like a crash.
- `late`: wait for session/cancel, then send a request_permission; reply with the outcome it got.
- `ask-fail`: a request_permission, then the tool fails before anyone answers; reply with the outcome it got.
- `junk`: a line that is not JSON, a frame nested 100000 deep, a request_permission whose toolCallId is a list, and a
  2 MiB session/update; reply with the error code of the list frame.
- `deaf`: end the turn, then stop reading stdin, so the client's writes fill the pipe.
Session ids in FAKE_AGY_KNOWN (comma list) can be resumed or loaded; others give -32002, as agy does.
FAKE_AGY_RESUME_AS: session/resume returns this session id instead of the one asked for.
FAKE_AGY_REFUSE (comma list of config ids): session/set_config_option for them gives -32602.
FAKE_AGY_KEEP (comma list of config ids): session/set_config_option for them succeeds but keeps the old value.
"""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

HERE = Path(__file__).resolve().parent
NEW_SESSION = 'fa4e0000-0000-4000-8000-000000000001'


def fixture(name):
    return json.loads((HERE / name).read_text())


class Fake:
    def __init__(self):
        self.write_lock = threading.Lock()
        self.next_id = 0
        self.waiting = {}  # our request id -> threading.Event + reply
        self.sessions = {}  # session id -> config options
        self.closed = set()
        self.turn = None  # {'session', 'rid', 'cancel': Event}
        self.known = set(filter(None, os.environ.get('FAKE_AGY_KNOWN', '').split(',')))
        self.log = os.environ.get('FAKE_AGY_LOG')
        self.resume_as = os.environ.get('FAKE_AGY_RESUME_AS')
        self.refuse = set(filter(None, os.environ.get('FAKE_AGY_REFUSE', '').split(',')))
        self.keep = set(filter(None, os.environ.get('FAKE_AGY_KEEP', '').split(',')))
        self.hold_config = os.environ.get('FAKE_AGY_HOLD_CONFIG') == '1'
        self.deaf = threading.Event()
        child_pid_file = os.environ.get('FAKE_AGY_CHILD_PID')
        if child_pid_file:
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])
            Path(child_pid_file).write_text(f'{child.pid}\n')

    def send(self, frame):
        frame = {'jsonrpc': '2.0', **frame}
        self.send_line(json.dumps(frame, separators=(',', ':')) + '\n')

    def send_line(self, line):
        with self.write_lock:
            if self.log:
                with open(self.log, 'a') as handle:
                    handle.write('<< ' + line)
            sys.stdout.write(line)
            sys.stdout.flush()

    def result(self, rid, result):
        self.send({'id': rid, 'result': result})

    def error(self, rid, code, message):
        self.send({'id': rid, 'error': {'code': code, 'message': message}})

    def update(self, session, update):
        self.send({'method': 'session/update', 'params': {'sessionId': session, 'update': update}})

    def ask_client(self, method, params, timeout=30):
        with self.write_lock:
            self.next_id += 1
            rid = str(self.next_id)  # agy 1.5.30 sends string ids that start at "1"
            box = {'event': threading.Event()}
            self.waiting[rid] = box
        self.send({'id': rid, 'method': method, 'params': params})
        box['event'].wait(timeout)
        self.waiting.pop(rid, None)
        return box.get('frame')

    # requests from the client ---------------------------------------------------------------------------------------
    def handle(self, frame):
        if self.log:
            with open(self.log, 'a') as handle:
                handle.write('>> ' + json.dumps(frame, separators=(',', ':')) + '\n')
        method, rid, params = frame.get('method'), frame.get('id'), frame.get('params') or {}
        if method is None:
            box = self.waiting.get(rid)
            if box is not None:
                box['frame'] = frame
                box['event'].set()
            return
        if method == 'session/cancel':
            if self.turn and self.turn['session'] == params.get('sessionId'):
                self.turn['cancel'].set()
            return
        if rid is None:
            return
        if method == 'initialize':
            self.result(rid, fixture('initialize.json')['result'])
        elif method == 'session/new':
            result = copy.deepcopy(fixture('session_new.json')['result'])
            result['sessionId'] = NEW_SESSION
            self.sessions[NEW_SESSION] = result['configOptions']
            self.result(rid, result)
        elif method in ('session/resume', 'session/load'):
            session = params.get('sessionId')
            if session not in self.known and session not in self.sessions:
                self.error(rid, -32002, f'Session not found: {session}')
                return
            result = copy.deepcopy(fixture('session_resume.json')['result'])
            result['sessionId'] = self.resume_as or session
            self.sessions[session] = result['configOptions']  # agy resets model, effort and mode on resume
            self.closed.discard(session)
            if method == 'session/load':
                self.update(session, {'sessionUpdate': 'user_message_chunk',
                                      'content': {'type': 'text', 'text': 'old prompt'}})
                result.pop('sessionId')
            self.result(rid, result)
        elif method == 'session/set_config_option':
            if self.hold_config:
                return
            options = self.sessions.get(params.get('sessionId'))
            option = next((o for o in options or () if o['id'] == params.get('configId')), None)
            if option is None or params.get('value') not in [v['value'] for v in option['options']] \
                    or option['id'] in self.refuse:
                self.error(rid, -32602, 'Invalid params')
                return
            if option['id'] not in self.keep:
                option['currentValue'] = params['value']
            self.result(rid, {'configOptions': options})
        elif method == 'session/close':
            self.closed.add(params.get('sessionId'))
            self.result(rid, {})
        elif method == 'session/prompt':
            session = params.get('sessionId')
            if session not in self.sessions or session in self.closed:
                self.error(rid, -32002, f'Session not found: {session}')
                return
            text = ''.join(part.get('text', '') for part in params.get('prompt') or ())
            if text == 'deaf':
                self.deaf.set()  # set before the main loop reads the next line
            self.turn = {'session': session, 'rid': rid, 'cancel': threading.Event()}
            threading.Thread(target=self.run_turn, args=(self.turn, text), daemon=True).start()
        else:
            self.error(rid, -32601, f'Method not found: {method}')

    def end(self, turn, reason):
        if self.turn is turn:
            self.turn = None
        self.result(turn['rid'], {'stopReason': reason})

    def say(self, turn, text):
        self.update(turn['session'], {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': text}})

    def run_turn(self, turn, text):
        session = turn['session']
        word, _, rest = text.partition(' ')
        if word == 'exit':
            os._exit(9)
        if word == 'say':
            self.say(turn, rest)
            self.end(turn, 'end_turn')
        elif word == 'wait':
            turn['cancel'].wait(60)
            self.end(turn, 'cancelled')
        elif word == 'run':
            out = subprocess.run([sys.executable, '-c', rest], capture_output=True, text=True, timeout=30)
            self.say(turn, (out.stdout + out.stderr).strip())
            self.end(turn, 'end_turn')
        elif word in ('fs', 'bad-permission'):
            if word == 'fs':
                reply = self.ask_client('fs/read_text_file', {'sessionId': session, 'path': '/etc/hostname'})
            else:
                reply = self.ask_client('session/request_permission', {'sessionId': session, 'toolCall': {}})
            self.say(turn, json.dumps((reply or {}).get('error', {}).get('code')))
            self.end(turn, 'end_turn')
        elif word == 'ask':
            params = copy.deepcopy(fixture('permission_command.json')['params'])
            params['sessionId'] = session
            call_id = params['toolCall']['toolCallId']
            self.update(session, {**params['toolCall'], 'sessionUpdate': 'tool_call'})
            box = {}

            def wait_answer():
                box['frame'] = self.ask_client('session/request_permission', params, timeout=120)

            waiter = threading.Thread(target=wait_answer, daemon=True)
            waiter.start()
            while waiter.is_alive() and not turn['cancel'].is_set():
                waiter.join(0.05)
            if turn['cancel'].is_set():
                waiter.join(5)  # the client answers "cancelled" after session/cancel
                self.end(turn, 'cancelled')
                return
            outcome = ((box.get('frame') or {}).get('result') or {}).get('outcome') or {}
            if outcome.get('outcome') == 'cancelled':
                self.end(turn, 'cancelled')
                return
            status = 'completed' if outcome.get('optionId') == 'allow' else 'failed'
            self.update(session, {'sessionUpdate': 'tool_call_update', 'toolCallId': call_id, 'status': status})
            self.say(turn, f'tool {status}')
            self.end(turn, 'end_turn')
        elif word == 'late':
            turn['cancel'].wait(60)
            params = copy.deepcopy(fixture('permission_command.json')['params'])
            params['sessionId'] = session
            reply = self.ask_client('session/request_permission', params, timeout=10)
            self.say(turn, 'late: ' + json.dumps((reply or {}).get('result', {}).get('outcome')))
            self.end(turn, 'cancelled')
        elif word == 'ask-fail':
            params = copy.deepcopy(fixture('permission_command.json')['params'])
            params['sessionId'] = session
            call_id = params['toolCall']['toolCallId']
            self.update(session, {**params['toolCall'], 'sessionUpdate': 'tool_call'})
            box = {}
            waiter = threading.Thread(target=lambda: box.update(frame=self.ask_client(
                'session/request_permission', params, timeout=10)), daemon=True)
            waiter.start()
            while not self.waiting and waiter.is_alive():
                waiter.join(0.01)
            self.update(session, {'sessionUpdate': 'tool_call_update', 'toolCallId': call_id, 'status': 'failed'})
            waiter.join(15)
            self.say(turn, 'after fail: ' + json.dumps(((box.get('frame') or {}).get('result') or {}).get('outcome')))
            self.end(turn, 'end_turn')
        elif word == 'ask-many':
            count = int(rest.strip() or '2')
            boxes = []
            waiters = []
            for idx in range(1, count + 1):
                params = copy.deepcopy(fixture('permission_command.json')['params'])
                params['sessionId'] = session
                params['toolCall']['toolCallId'] = f'call-{idx}'
                self.update(session, {**params['toolCall'], 'sessionUpdate': 'tool_call'})
                box = {}
                boxes.append(box)

                def wait_one(p=params, b=box):
                    b['frame'] = self.ask_client('session/request_permission', p, timeout=120)

                t = threading.Thread(target=wait_one, daemon=True)
                t.start()
                waiters.append(t)
            while any(t.is_alive() for t in waiters) and not turn['cancel'].is_set():
                for t in waiters:
                    t.join(0.05)
            self.end(turn, 'cancelled' if turn['cancel'].is_set() else 'end_turn')
        elif word == 'junk':
            self.send_line('this is not json\n')
            self.send_line('[' * 100000 + ']' * 100000 + '\n')
            params = copy.deepcopy(fixture('permission_command.json')['params'])
            params['sessionId'] = session
            params['toolCall']['toolCallId'] = ['not', 'a', 'string']
            reply = self.ask_client('session/request_permission', params, timeout=10)
            self.update(session, {'sessionUpdate': 'agent_message_chunk',
                                  'content': {'type': 'text', 'text': 'y' * (2 << 20)}})
            self.say(turn, 'junk: ' + json.dumps((reply or {}).get('error', {}).get('code')))
            self.end(turn, 'end_turn')
        elif word == 'deaf':
            self.end(turn, 'end_turn')
        else:
            self.say(turn, 'unknown script')
            self.end(turn, 'end_turn')


def main():
    fake = Fake()
    for line in sys.stdin:
        line = line.strip()
        if line:
            fake.handle(json.loads(line))
        if fake.deaf.is_set():
            threading.Event().wait()  # never read stdin again


if __name__ == '__main__':
    main()

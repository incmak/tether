"""HTTP routes for Settings › Notifications › Urgent calls (B350 step 5).

  GET  /mobile/api/urgent-calls   settings, PIN state, planner state, setup and readiness
  POST /mobile/api/urgent-calls   {action: settings, mode, day_start, day_end}
                                  | {action: pin, pin}          set or change the 4-digit call PIN
                                  | {action: remove_pin}
                                  | {action: end_dnd}           end do-not-disturb and the decline hold
                                  | {action: test_call}
                                  | {action: connect, url, token, approval}
                                  | {action: disconnect, approval}
                                  | {action: start_worker}

server.py checks sign-in, Origin and the X-Codex-Mobile header before it calls post(). server.py calls configure()
once the planner, the driver and the PIN store exist. Logs and audit lines never hold a PIN or posting token.
"""
import json
import re
import threading

import approval
import briskbot_calls
import call_driver
import call_setup

PATH = '/mobile/api/urgent-calls'
BODY_LIMIT = 16384
DAY_MAX = 8
PIN = re.compile(r'[0-9]{4}')

_parts = {}
_lock = threading.Lock()
# The planner cannot reserve a call between the setup check and the credential change.
setup_lock = threading.Lock()


class Refused(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status = status


def configure(*, settings, pins, planner, driver, record=None, bot_config=briskbot_calls, worker=call_setup):
    """Attach the planner, driver and settings stores. Availability is checked on each request."""
    _parts.update(settings=settings, pins=pins, planner=planner, driver=driver, bot_config=bot_config, worker=worker,
                  record=record or (lambda *a, **k: None))


def handles(path):
    return path.split('?', 1)[0] == PATH


def state(*, worker_state=None):
    if not _parts:
        raise Refused(503, 'Urgent calls are not set up on this server.')
    planner, driver = _parts['planner'], _parts['driver']
    bot = _parts['bot_config']
    available = bot.available()
    status = planner.status() if available else None
    # A test call runs only in the driver; the planner does not count it.
    live = status is not None and (bool(status['live']) or driver.active is not None)
    if worker_state is None:
        worker_state = _parts['worker'].worker_state()
    return {
        'settings': dict(_parts['settings'].load()),
        'pin': dict(_parts['pins'].status()),
        'available': available,
        'setup': {'briskbot': bot.setup_state(), 'worker': worker_state},
        'ready': available and worker_state['state'] == 'running',
        'phone_approvals': bool(call_driver.PHONE_APPROVALS),
        'state': None if status is None else {
            'dnd_until': status['dnd_until'], 'hold_until': status['hold_until'],
            'calls_today': status['calls_today'], 'calls_max': DAY_MAX, 'live': live},
    }


def _body(handler):
    size = int(handler.headers.get('Content-Length', '0') or 0)
    if not 0 < size <= BODY_LIMIT:
        raise ValueError('Invalid request.')
    body = json.loads(handler.rfile.read(size))
    if not isinstance(body, dict) or not isinstance(body.get('action'), str):
        raise ValueError('Invalid request.')
    return body


def _need_calls():
    if not _parts['bot_config'].available():
        raise Refused(409, 'Urgent calls need BriskBot. Connect it in Plan usage › Urgent calls.')
    return _parts['planner']


def _change_bot(handler, body):
    payload = {key: value for key, value in body.items() if key != 'approval'}
    approval.require(handler, 'calls-setup', payload, body.get('approval'))
    bot = _parts['bot_config']
    with setup_lock:
        if _parts['planner'].status()['live'] or _parts['driver'].active is not None:
            raise Refused(409, 'A call is live now. Change the setup when it ends.')
        if body['action'] == 'connect':
            origin = bot.connect(body['url'], body['token'])
            summary = f'BriskBot connected for calls: {origin}'
        else:
            bot.disconnect()
            summary = 'BriskBot disconnected for calls'
    _parts['record']('setting.urgent_calls_bot', summary)


def act(handler, body):
    if not _parts:
        raise Refused(503, 'Urgent calls are not set up on this server.')
    action, record = body['action'], _parts['record']
    keys = body.keys()
    worker_state = None
    with _lock:
        if action == 'settings' and keys == {'action', 'mode', 'day_start', 'day_end'}:
            _parts['settings'].save({key: body[key] for key in ('mode', 'day_start', 'day_end')})
            record('setting.urgent_calls', f"Urgent calls: {body['mode']}, daytime {body['day_start']}–{body['day_end']}")
        elif action == 'pin' and keys == {'action', 'pin'}:
            if not isinstance(body['pin'], str) or not PIN.fullmatch(body['pin']):
                raise ValueError('The PIN must be 4 digits.')
            changed = _parts['pins'].is_set()
            _parts['pins'].set(body['pin'])
            record('setting.call_pin', 'Call PIN changed' if changed else 'Call PIN set')
        elif action == 'remove_pin' and keys == {'action'}:
            _parts['pins'].remove()
            record('setting.call_pin', 'Call PIN removed')
        elif action == 'end_dnd' and keys == {'action'}:
            _need_calls().calls_back_on()
            record('setting.urgent_calls_on', 'Calls back on')
        elif action == 'test_call' and keys == {'action'}:
            planner = _need_calls()
            if planner.status()['live']:
                raise Refused(409, 'A call is live now. Try the test when it ends.')
            # The driver checks for a live call under its own lock and runs the speech checks before it rings, so the
            # answer says whether the phone rings. The call itself runs on the driver's thread.
            try:
                _parts['driver'].test_call()
            except call_driver.CallRefused as exc:
                raise Refused(409, f'No test call: {exc}.') from None
            record('setting.urgent_call_test', 'Test call started')
        elif ((action == 'connect' and keys - {'approval'} == {'action', 'url', 'token'})
              or (action == 'disconnect' and keys - {'approval'} == {'action'})):
            _change_bot(handler, body)
        elif action == 'start_worker' and keys == {'action'}:
            worker_state = _parts['worker'].start_worker()
            record('setting.urgent_calls_worker', 'Call speech worker started')
        else:
            raise ValueError('Choose settings, pin, remove_pin, end_dnd, test_call, connect, disconnect or start_worker.')
    return state(worker_state=worker_state)


def _answer(handler, work):
    try:
        handler.respond(200, work())
    except approval.ApprovalError as exc:
        approval.error(handler, exc)
    except Refused as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except (ValueError, UnicodeError) as exc:
        handler.respond(400, {'error': str(exc) or 'Invalid request.'})
    except OSError:
        handler.respond(500, {'error': 'Tether could not read or write its files.'})


def get(handler):
    _answer(handler, state)


def post(handler):
    _answer(handler, lambda: act(handler, _body(handler)))

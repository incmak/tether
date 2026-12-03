"""HTTP routes for Settings › Notifications › Urgent calls (B350 step 5).

  GET  /mobile/api/urgent-calls   settings, PIN state, planner state, whether calls can be placed
  POST /mobile/api/urgent-calls   {action: settings, mode, day_start, day_end}
                                  | {action: pin, pin}          set or change the 4-digit call PIN
                                  | {action: remove_pin}
                                  | {action: end_dnd}           end do-not-disturb and the decline hold
                                  | {action: test_call}

server.py checks sign-in, Origin and the X-Codex-Mobile header before it calls post(). server.py calls configure()
once the planner, the driver and the PIN store exist. Logs and audit lines never hold a PIN.
"""
import json
import re
import threading

import call_driver

PATH = '/mobile/api/urgent-calls'
BODY_LIMIT = 1024
DAY_MAX = 8
PIN = re.compile(r'[0-9]{4}')

_parts = {}
_lock = threading.Lock()


class Refused(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status = status


def configure(*, settings, pins, planner=None, driver=None, record=None):
    """settings: module with load() and save(dict). pins: PinStore. planner and driver are None when BriskBot is not
    set up; then the state shows calls as unavailable. record(kind, summary) writes the audit log."""
    _parts.update(settings=settings, pins=pins, planner=planner, driver=driver, record=record or (lambda *a, **k: None))


def handles(path):
    return path.split('?', 1)[0] == PATH


def state():
    if not _parts:
        raise Refused(503, 'Urgent calls are not set up on this server.')
    planner, driver = _parts['planner'], _parts['driver']
    status = planner.status() if planner is not None else None
    # A test call runs only in the driver; the planner does not count it.
    live = status is not None and (bool(status['live']) or getattr(driver, 'active', None) is not None)
    return {
        'settings': dict(_parts['settings'].load()),
        'pin': dict(_parts['pins'].status()),
        'available': planner is not None and driver is not None,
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
    if _parts['planner'] is None or _parts['driver'] is None:
        raise Refused(409, 'Urgent calls need BriskBot. Set it up in Settings › Agents › Setup.')
    return _parts['planner']


def act(body):
    if not _parts:
        raise Refused(503, 'Urgent calls are not set up on this server.')
    action, record = body['action'], _parts['record']
    with _lock:
        if action == 'settings' and set(body) == {'action', 'mode', 'day_start', 'day_end'}:
            _parts['settings'].save({key: body[key] for key in ('mode', 'day_start', 'day_end')})
            record('setting.urgent_calls', f"Urgent calls: {body['mode']}, daytime {body['day_start']}–{body['day_end']}")
        elif action == 'pin' and set(body) == {'action', 'pin'}:
            if not isinstance(body['pin'], str) or not PIN.fullmatch(body['pin']):
                raise ValueError('The PIN must be 4 digits.')
            changed = _parts['pins'].is_set()
            _parts['pins'].set(body['pin'])
            record('setting.call_pin', 'Call PIN changed' if changed else 'Call PIN set')
        elif action == 'remove_pin' and set(body) == {'action'}:
            _parts['pins'].remove()
            record('setting.call_pin', 'Call PIN removed')
        elif action == 'end_dnd' and set(body) == {'action'}:
            _need_calls().calls_back_on()
            record('setting.urgent_calls_on', 'Calls back on')
        elif action == 'test_call' and set(body) == {'action'}:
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
        else:
            raise ValueError('Choose settings, pin, remove_pin, end_dnd or test_call.')
    return state()


def _answer(handler, work):
    try:
        handler.respond(200, work())
    except Refused as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except (ValueError, UnicodeError) as exc:
        handler.respond(400, {'error': str(exc) or 'Invalid request.'})
    except OSError:
        handler.respond(500, {'error': 'Tether could not read or write its files.'})


def get(handler):
    _answer(handler, state)


def post(handler):
    _answer(handler, lambda: act(_body(handler)))

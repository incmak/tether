"""Persistent PIN and attempt limits for call approvals."""
import hashlib
import hmac
import json
import math
from pathlib import Path
import re
import secrets
import threading
import time

from call_settings import write_private_json

PIN = re.compile(r'[0-9]{4}')
SCRYPT = dict(n=2**14, r=8, p=1)
WINDOW = 24 * 3600
ALERT = ('Urgent call: 5 wrong PIN tries in 24 hours. '
         'Call approvals are locked until you reset the PIN in Tether.')


def _hash(pin, salt):
    return hashlib.scrypt(pin.encode('ascii'), salt=salt, **SCRYPT)


class PinStore:
    def __init__(self, path, clock=time.time, alert=lambda text: None):
        self.path, self.clock, self.alert = Path(path), clock, alert
        self.lock = threading.Lock()
        self.write_failed = False

    def _read(self):
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if (any(type(data[k]) is not int or data[k] != v for k, v in SCRYPT.items())
                    or not re.fullmatch(r'[0-9a-f]{128}', data['hash'])
                    or not re.fullmatch(r'[0-9a-f]{32}', data['salt'])
                    or not isinstance(data['locked'], bool)
                    or not isinstance(data['wrong'], list)
                    or not isinstance(data['calls'], dict)
                    or not all(type(at) in (int, float) and math.isfinite(at) for at in data['wrong'])
                    or not all(isinstance(call, str) and isinstance(attempt, list) and len(attempt) == 2
                               and type(attempt[0]) is int and 1 <= attempt[0] <= 3
                               and type(attempt[1]) in (int, float) and math.isfinite(attempt[1])
                               for call, attempt in data['calls'].items())):
                raise ValueError('Invalid PIN store.')
        except FileNotFoundError:
            return None, self.write_failed
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
            return None, True
        return data, data['locked'] or self.write_failed

    def set(self, pin):
        if not isinstance(pin, str) or PIN.fullmatch(pin) is None:
            raise ValueError('Enter four ASCII digits.')
        salt = secrets.token_bytes(16)
        data = dict(SCRYPT, salt=salt.hex(), hash=_hash(pin, salt).hex(), locked=False, wrong=[], calls={})
        with self.lock:
            write_private_json(self.path, data)
            self.write_failed = False

    def remove(self):
        with self.lock:
            self.path.unlink(missing_ok=True)
            self.write_failed = False

    def is_set(self):
        return self.status()['set']

    def status(self):
        with self.lock:
            data, locked = self._read()
            now = self.clock()
            return dict(set=data is not None, locked=locked,
                        wrong_24h=sum(at > now - WINDOW for at in data['wrong']) if data else 0)

    def usable(self, call_id):
        with self.lock:
            data, locked = self._read()
            return data is not None and not locked and data['calls'].get(call_id, [0])[0] < 3

    def check(self, pin, call_id):
        with self.lock:
            data, locked = self._read()
            if locked:
                return 'locked'
            if data is None:
                return 'unset'
            previous = data['calls'].get(call_id)
            count = previous[0] if previous else 0
            if count >= 3:
                return 'call_locked'
            now = self.clock()
            data['wrong'] = [at for at in data['wrong'] if at > now - WINDOW]
            # Calls are capped at 15 min. Retain their counts well past that cap, including across a restart.
            data['calls'] = {key: item for key, item in data['calls'].items() if key == call_id or item[1] > now - WINDOW}
            count += 1
            data['wrong'].append(now)
            data['calls'][call_id] = [count, now]
            locked = data['locked'] = len(data['wrong']) >= 5
            data['last_attempt'] = {'at': now, 'call_id': call_id, 'ok': False}
            try:
                write_private_json(self.path, data)
            except OSError:
                self.write_failed = True
                return 'locked'

            matched = (isinstance(pin, str) and PIN.fullmatch(pin)
                       and hmac.compare_digest(_hash(pin, bytes.fromhex(data['salt'])), bytes.fromhex(data['hash'])))
            if matched:
                data['wrong'].pop()
                if previous is None:
                    del data['calls'][call_id]
                else:
                    data['calls'][call_id] = previous
                data['locked'] = False
                data['last_attempt']['ok'] = True
                try:
                    write_private_json(self.path, data)
                except OSError:
                    pass  # The attempt is already counted on disk.
                else:
                    locked = False
        if locked:
            self.alert(ALERT)
        if matched:
            return 'ok'
        return 'locked' if locked else 'call_locked' if count >= 3 else 'wrong'

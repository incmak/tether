"""PIN limits and persistence without wall-clock waits."""
import unittest_isolated  # noqa: F401
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

import call_pin
from call_pin import ALERT, PinStore, WINDOW


class PinTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'pin.json'
        self.now = 100
        self.alert = mock.Mock()
        self.store = self.open()

    def open(self):
        return PinStore(self.path, clock=lambda: self.now, alert=self.alert)

    def test_set_check_and_remove(self):
        self.assertEqual(self.store.check('9082', 'call'), 'unset')
        self.assertEqual(self.store.status(), {'set': False, 'locked': False, 'wrong_24h': 0})
        self.store.set('9082')
        data = json.loads(self.path.read_text())
        self.assertEqual((data['n'], data['r'], data['p'], len(bytes.fromhex(data['salt']))), (2**14, 8, 1, 16))
        self.assertNotIn('pin', data)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertTrue(self.open().usable('call'))
        self.assertEqual(self.open().check('9082', 'call'), 'ok')
        self.assertTrue(json.loads(self.path.read_text())['last_attempt']['ok'])
        self.store.remove()
        self.assertFalse(self.open().is_set())
        self.assertFalse(self.path.exists())

    def test_pin_only_accepts_four_ascii_digits(self):
        for pin in (1234, ' 1234', '12345', '123４', '1234\n', '1a34', ''):
            with self.subTest(pin=pin), self.assertRaises(ValueError):
                self.store.set(pin)
        self.assertFalse(self.path.exists())

    def test_three_wrong_attempts_lock_one_call_across_instances(self):
        self.store.set('6014')
        self.assertEqual(self.store.check('9999', 'first'), 'wrong')
        self.assertEqual(self.open().check('6014', 'first'), 'ok')
        self.assertEqual(self.open().check('9999', 'first'), 'wrong')
        self.assertEqual(self.open().check('9999', 'first'), 'call_locked')
        self.assertFalse(self.open().usable('first'))
        self.assertEqual(self.open().check('6014', 'first'), 'call_locked')
        self.assertTrue(self.store.usable('second'))
        self.assertEqual(self.store.status()['wrong_24h'], 3)

    def test_five_wrong_attempts_lock_all_calls_until_reset_and_alert_once(self):
        self.store.set('6014')
        for call_id in ('a', 'a', 'b', 'b'):
            self.assertEqual(self.store.check('9999', call_id), 'wrong')
        self.assertEqual(self.open().check('9999', 'c'), 'locked')
        self.alert.assert_called_once_with(ALERT)
        self.assertEqual(self.store.status(), {'set': True, 'locked': True, 'wrong_24h': 5})
        self.now += WINDOW + 5
        self.assertEqual(self.open().status(), {'set': True, 'locked': True, 'wrong_24h': 0})
        self.assertEqual(self.open().check('6014', 'new'), 'locked')
        self.alert.assert_called_once()
        self.store.set('9288')
        self.assertTrue(self.open().usable('a'))
        self.assertEqual(self.store.check('9288', 'a'), 'ok')

    def test_attempt_window_expires_at_24_hours(self):
        self.store.set('1098')
        self.assertEqual(self.store.check('9999', 'first'), 'wrong')
        self.now += WINDOW - 1
        self.assertEqual(self.store.status()['wrong_24h'], 1)
        self.now += 1
        self.assertEqual(self.open().status()['wrong_24h'], 0)
        for call_id in ('a', 'a', 'b', 'b'):
            self.assertEqual(self.store.check('9999', call_id), 'wrong')
        self.alert.assert_not_called()

    def test_corrupt_file_fails_closed(self):
        for data in ('{"hash":', '{}', '[]', b'\xff'):
            with self.subTest(data=data):
                self.path.write_bytes(data if isinstance(data, bytes) else data.encode())
                self.assertEqual(self.open().status(), {'set': False, 'locked': True, 'wrong_24h': 0})
                self.assertFalse(self.store.usable('a'))
                self.assertEqual(self.store.check('1234', 'a'), 'locked')

    def test_attempt_persistence_error_never_authorizes(self):
        self.store.set('5016')
        with mock.patch('call_pin.write_private_json', side_effect=OSError), \
             mock.patch('call_pin.hmac.compare_digest', wraps=call_pin.hmac.compare_digest) as compare:
            self.assertEqual(self.store.check('5016', 'call'), 'locked')
            compare.assert_not_called()
        self.assertFalse(self.store.usable('call'))
        self.assertEqual(self.open().status()['wrong_24h'], 0)
        self.store.set('5016')
        self.assertTrue(self.store.usable('call'))

    def test_failed_cleanup_keeps_count_or_lockout_after_restart(self):
        write = call_pin.write_private_json
        for previous in (0, 4):
            with self.subTest(previous=previous):
                self.store.set('5016')
                for call_id in ('a', 'a', 'b', 'b')[:previous]:
                    self.assertEqual(self.store.check('0000', call_id), 'wrong')
                with mock.patch('call_pin.write_private_json') as save:
                    def write_first(path, state):
                        if save.call_count == 2:
                            raise OSError
                        write(path, state)

                    save.side_effect = write_first
                    self.assertEqual(self.store.check('5016', 'c'), 'ok')
                self.assertEqual(save.call_count, 2)
                self.assertEqual(self.open().status(),
                                 {'set': True, 'locked': previous == 4, 'wrong_24h': previous + 1})

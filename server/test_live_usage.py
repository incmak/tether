import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import live_usage
import paths
import plan_usage

RESULT = json.loads((Path(__file__).with_name('fixtures') / 'codex_0.172.0_rate_limits'
                     / 'account_rate_limits_read.json').read_text())


class LiveUsageTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=self.home))
        self.enterContext(patch.object(paths, 'CACHE', Path(self.home)))
        self.enterContext(patch.object(live_usage, '_cache', {}))

    def test_codex_week_window_and_cache(self):
        calls = []
        ask = lambda: calls.append(1) or RESULT
        entry = live_usage.check(30, now=1000, ask=ask)
        self.assertEqual(entry['report'], {
            'windows': [{'label': '7d', 'name': 'Weekly limit', 'percent': 92, 'resets_at': 1797045246,
                         'period': 'weekly', 'headline': True, 'severity': None}],
            'reported_at': 1000, 'session_limit': False, 'source': 'live'})
        self.assertEqual(entry['report'], plan_usage.latest('codex'))
        live_usage.check(30, now=1020, ask=ask)
        self.assertEqual(len(calls), 1)  # inside max_age: no second app-server run

    def test_failure_keeps_the_last_report(self):
        live_usage.check(30, now=1000, ask=lambda: RESULT)
        def broken():
            raise TimeoutError('Codex did not answer in time.')
        entry = live_usage.check(30, now=1100, ask=broken)
        self.assertEqual(entry['error'], 'Codex did not answer in time.')
        self.assertEqual(entry['report']['windows'][0]['percent'], 92)
        self.assertEqual(entry['report'], plan_usage.latest('codex'))

    def test_zero_percent_five_hour_window_and_another_duration(self):
        reply = deepcopy(RESULT)
        reply['rateLimits']['secondary'] = {'windowDurationMins': 300, 'usedPercent': 0, 'resetsAt': 1797045246}
        report = live_usage.check(30, now=1000, ask=lambda: reply)['report']
        self.assertTrue(report['session_limit'])
        self.assertEqual(report['windows'][1], {
            'label': '5h', 'name': '5h limit', 'percent': 0, 'resets_at': 1797045246,
            'period': 'five_hour', 'headline': False, 'severity': None})
        reply['rateLimits']['secondary'].update(windowDurationMins=90, usedPercent=100)
        report = live_usage.check(30, now=1030, ask=lambda: reply)['report']
        self.assertFalse(report['session_limit'])
        self.assertEqual(report['windows'][1], {
            'label': '1.5h', 'name': '1.5h limit', 'percent': 100, 'resets_at': 1797045246,
            'period': None, 'headline': True, 'severity': None})
        self.assertFalse(report['windows'][0]['headline'])

    def test_empty_reply_has_unknown_session_limit(self):
        report = live_usage.check(30, now=1000, ask=lambda: {'rateLimits': {'primary': None, 'secondary': None}})['report']
        self.assertEqual(report['windows'], [])
        self.assertIsNone(report['session_limit'])

    def test_app_server_exchange_with_a_fake_server(self):
        fake = ('import json,os,sys\n'
                'assert os.path.samefile(os.getcwd(), sys.argv[1])\n'
                'for line in sys.stdin:\n'
                ' m=json.loads(line)\n'
                ' if m.get("id")==1: print(json.dumps({"id":1,"result":{}}),flush=True)\n'
                ' if m.get("id")==2: print(json.dumps({"id":2,"result":%r}),flush=True)\n' % RESULT)
        result = live_usage.ask_app_server((sys.executable, '-c', fake, self.home), timeout=10)
        self.assertEqual(result, RESULT)

    def test_silent_server_times_out(self):
        with self.assertRaises(TimeoutError):
            live_usage.ask_app_server((sys.executable, '-c', 'import time; time.sleep(30)'), timeout=1)


if __name__ == '__main__':
    unittest.main()

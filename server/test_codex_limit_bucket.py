"""Codex plan usage comes from the account-wide `codex` limit only, the one Codex's footer and /status show.

Codex 0.177.3 writes the last rate-limit snapshot of a response into token_count. When a model has its own limit,
that snapshot carries another limit_id, and the sidebar showed that model's figures as the account's."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import live_usage
import paths
import server


def token_count(stamp, used, limit_id='codex'):
    rates = {'primary': {'used_percent': used, 'window_minutes': 10080, 'resets_at': 2000000000}}
    if limit_id is not None:
        rates['limit_id'] = limit_id
    return {'timestamp': stamp, 'type': 'event_msg', 'payload': {'type': 'token_count', 'info': None, 'rate_limits': rates}}


class CodexLimitBucket(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.day = root / 'codex' / 'sessions' / '2026' / '12' / '15'
        self.day.mkdir(parents=True)
        for target, name, value in ((paths, 'CODEX', root / 'codex'), (paths, 'CACHE', root / 'cache'),
                                    (server, 'RATES_FILE', root / 'rates.json'),
                                    (live_usage, '_cache', {'at': 2000000000, 'report': None, 'error': None})):
            self.enterContext(patch.object(target, name, value))
        self.enterContext(patch.object(server.accounts, 'summary', return_value={}))

    def write(self, name, *entries):
        with (self.day / f'rollout-{name}.jsonl').open('a') as stream:
            for entry in entries:
                stream.write(json.dumps(entry) + '\n')

    def served(self):
        report = server.usage_summary(now=1900000000, live_age=600, wait=False)['codex']
        return [(window['label'], window['percent']) for window in report['windows']], report['reported_at']

    def test_newer_other_model_limit_does_not_replace_account_figure(self):
        self.write('a', token_count('2026-12-15T10:00:00Z', 9.0))
        self.write('b', token_count('2026-12-15T10:01:00Z', 10.0, 'codex_bengalfox'))
        windows, reported = self.served()
        self.assertEqual(windows, [('7d', 9.0)])
        self.assertEqual(reported, server.plan_usage.epoch('2026-12-15T10:00:00Z'))

    def test_same_file_falls_back_to_older_account_record(self):
        self.write('a', token_count('2026-12-15T10:00:00Z', 9.0), token_count('2026-12-15T10:01:00Z', 40.0, 'CODEX_other'))
        self.assertEqual(server.recent_rates()[0][0]['percent'], 9.0)

    def test_newer_account_record_still_wins_and_old_codex_without_limit_id_counts(self):
        self.write('a', token_count('2026-12-15T10:00:00Z', 9.0))
        self.write('b', token_count('2026-12-15T10:02:00Z', 10.0, None))
        self.write('c', token_count('2026-12-15T10:03:00Z', 11.0, 'Codex'))
        self.assertEqual(self.served()[0], [('7d', 11.0)])

    def test_limit_id_variants(self):
        # Codex's TUI takes a missing id as `codex` and compares ignoring ASCII case (chatwidget/rate_limits.rs).
        for limit_id, kept in ((None, True), ('codex', True), ('Codex', True), ('CODEX', True),
                               ('codex_bengalfox', False), ('codex-other', False), ('', False), (7, False)):
            with self.subTest(limit_id=limit_id):
                record = token_count('2026-12-15T10:00:00Z', 9.0, limit_id)['payload']['rate_limits']
                self.assertIs(server.account_rates(record), record if kept else None)
        legacy = {'primary': {'used_percent': 9.0, 'window_minutes': 10080}, 'limit_id': None}  # JSON null
        self.assertIs(server.account_rates(legacy), legacy)
        self.assertIsNone(server.account_rates(None))

    def test_only_other_model_records_leave_no_rollout_figure(self):
        self.write('b', token_count('2026-12-15T10:01:00Z', 10.0, 'codex_bengalfox'))
        self.assertEqual(server.recent_rates(), ([], None))

    def test_tab_rings_keep_account_figure_after_other_model_turn(self):
        state = server.codex_state()
        server.codex_consume(state, 0, token_count('2026-12-15T10:00:00Z', 9.0))
        server.codex_consume(state, 1, token_count('2026-12-15T10:01:00Z', 10.0, 'codex_bengalfox'))
        self.assertEqual([window['percent'] for window in state['usage'][1]], [9.0])
        self.assertEqual(state['usage'][2], '2026-12-15T10:00:00Z')


if __name__ == '__main__':
    unittest.main()

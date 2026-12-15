"""Codex plan usage comes from the account-wide `codex` limit only, the one Codex's footer and /status show.

Codex 0.177.3 writes the last rate-limit snapshot of a response into token_count. When a model has its own limit,
that snapshot carries another limit_id, and the sidebar showed that model's figures as the account's."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
from pathlib import Path
import tempfile
import threading
import unittest
import unittest.mock
from unittest.mock import patch

import antigravity
import claude_probe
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
        # No test here may start a real probe or leave a thread behind. Every entry point that could launch
        # claude, codex or agy fails the test if reached; the refresh itself is a mock and gets its own lock.
        def refuse(*args, **kwargs):
            raise AssertionError('a live probe was reached')
        for target, name in ((claude_probe, 'check_usage'), (claude_probe, '_read_usage'),
                             (live_usage, 'ask_app_server'), (antigravity, 'ask_gemini_usage'),
                             (antigravity, 'check_gemini_usage')):
            self.enterContext(patch.object(target, name, refuse))
        self.check = self.enterContext(patch.object(server, '_check_plan_usage', return_value={}))
        self.enterContext(patch.object(server, '_usage_refresh_lock', threading.Lock()))
        self.others_fresh(2000000000)
        threads = set(threading.enumerate())
        self.addCleanup(lambda: self.assertEqual(
            [thread.name for thread in threading.enumerate() if thread not in threads and thread.is_alive()], []))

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

    # Freshness when the newest token_count is another model's limit and is skipped. Each source keeps its own
    # reported_at; the skipped record's time is never given to an older figure.
    OLD, OTHER = '2026-12-15T10:00:00Z', '2026-12-15T10:05:00Z'

    def live(self, percent, reported_at):
        server.plan_usage.save('codex', live_usage.snapshot(
            [live_usage.codex_window(10080, percent, 2000000000, label='primary')], reported_at, 'live'))

    def saved(self, percent, reported_at):
        server.RATES_FILE.write_text(json.dumps({'reported_at': reported_at, 'windows': [
            {'label': '7d', 'percent': percent, 'window_minutes': 10080, 'resets_at': 2000000000}]}))

    def others_fresh(self, now):
        # Claude and Gemini count as checked, so only Codex decides whether a live check is due.
        self.enterContext(patch.object(server.claude_probe, 'usage_status', return_value=(now, None)))
        self.enterContext(patch.object(server.antigravity, 'gemini_usage_available', return_value=False))

    def test_skipped_record_live_report_wins_when_newer(self):
        epoch = server.plan_usage.epoch
        self.write('a', token_count(self.OLD, 9.0))
        self.write('b', token_count(self.OTHER, 40.0, 'codex_bengalfox'))
        self.live(9.2, epoch(self.OLD) + 120)
        self.saved(9.1, epoch(self.OLD) + 60)
        self.assertEqual(self.served(), ([('7d', 9.2)], epoch(self.OLD) + 120))
        self.assertEqual(server.usage_summary(now=1900000000, live_age=600, wait=False)['codex']['source'], 'live')

    def test_skipped_record_saved_report_wins_when_newer(self):
        epoch = server.plan_usage.epoch
        self.write('a', token_count(self.OLD, 9.0))
        self.write('b', token_count(self.OTHER, 40.0, 'codex_bengalfox'))
        self.live(9.2, epoch(self.OLD) - 300)
        self.saved(9.1, self.OLD)
        self.assertEqual(self.served(), ([('7d', 9.1)], epoch(self.OLD)))

    def test_skipped_record_older_account_record_keeps_its_own_time(self):
        epoch = server.plan_usage.epoch
        self.write('a', token_count(self.OLD, 9.0))
        self.write('b', token_count(self.OTHER, 40.0, 'codex_bengalfox'))
        windows, reported = self.served()
        self.assertEqual(windows, [('7d', 9.0)])
        self.assertEqual(reported, epoch(self.OLD))
        self.assertNotEqual(reported, epoch(self.OTHER))

    def test_live_failure_reports_error_and_serves_older_figure_with_its_time(self):
        epoch = server.plan_usage.epoch
        self.write('a', token_count(self.OLD, 9.0))
        self.write('b', token_count(self.OTHER, 40.0, 'codex_bengalfox'))
        self.live(8.0, epoch(self.OLD) - 3600)  # last good live reply, before the failure
        live_usage._cache.update(at=1900000000 - 60, report=None, error='Codex app-server did not answer.')
        summary = server.usage_summary(now=1900000000, live_age=600, wait=False)
        self.check.assert_not_called()  # a failure is cached: no new ask until live_age passes
        self.assertEqual(summary['live_errors'], {'codex': 'Codex app-server did not answer.'})
        self.assertEqual(summary['codex']['reported_at'], epoch(self.OLD))
        self.assertEqual(summary['codex']['windows'][0]['percent'], 9.0)

    def test_skipped_newer_record_does_not_make_live_check_look_fresh(self):
        epoch = server.plan_usage.epoch
        now = epoch(self.OTHER) + 30  # the skipped record is 30 s old; the account figures are 330 s old
        self.write('a', token_count(self.OLD, 9.0))
        self.write('b', token_count(self.OTHER, 40.0, 'codex_bengalfox'))
        live_usage._cache.update(at=now - 700, report=None, error=None)
        started = []
        with patch.object(server.threading, 'Thread', side_effect=lambda **kw: started.append(kw) or unittest.mock.Mock()):
            summary = server.usage_summary(now=now, live_age=600, wait=False)
        self.assertEqual(len(started), 1)  # the live check is due
        self.assertEqual(started[0]['args'], (600,))
        self.assertEqual(summary['codex']['reported_at'], epoch(self.OLD))

    def test_rates_null_record_keeps_previous_stamp(self):
        state = server.codex_state()
        server.codex_consume(state, 0, token_count(self.OLD, 9.0))
        bare = token_count(self.OTHER, 0)
        bare['payload']['rate_limits'] = None
        server.codex_consume(state, 1, bare)
        self.assertEqual(state['usage'][2], self.OLD)
        self.assertEqual([window['percent'] for window in state['usage'][1]], [9.0])

    def test_tab_rings_keep_account_figure_after_other_model_turn(self):
        state = server.codex_state()
        server.codex_consume(state, 0, token_count('2026-12-15T10:00:00Z', 9.0))
        server.codex_consume(state, 1, token_count('2026-12-15T10:01:00Z', 10.0, 'codex_bengalfox'))
        self.assertEqual([window['percent'] for window in state['usage'][1]], [9.0])
        self.assertEqual(state['usage'][2], '2026-12-15T10:00:00Z')


if __name__ == '__main__':
    unittest.main()

"""Codex plan usage comes from the account-wide `codex` limit only, the one Codex's footer and /status show.

Codex 0.177.3 writes the last rate-limit snapshot of a response into token_count. When a model has its own limit,
that snapshot carries another limit_id, and the sidebar showed that model's figures as the account's."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import contextlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
from types import SimpleNamespace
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


REAL_CHECK = server._check_plan_usage
REAL_CLAUDE, REAL_CLAUDE_STATUS = claude_probe.check_usage, claude_probe.usage_status
REAL_GEMINI = antigravity.check_gemini_usage
LAUNCH = [(subprocess.Popen, '_execute_child'), (socket.socket, 'connect'), (socket.socket, 'connect_ex'),
          (socket, 'create_connection'), (socket, 'getaddrinfo')] + [
    (os, name) for name in ('system', 'popen', 'fork', 'forkpty', 'posix_spawn', 'posix_spawnp', 'execv', 'execve',
                            'execvp', 'execvpe', 'execl', 'execlp', 'spawnv', 'spawnve', 'spawnvp', 'spawnvpe')
    if hasattr(os, name)]


GUARD = {'on': 0, 'stuck': False, 'attempts': []}


def install_guard():
    """Wrap each launch target once, for the life of the process. A wrapper refuses while any Isolated test runs, and
    forever after a test left a thread running: restoring the originals at cleanup would let that thread through."""
    if GUARD.get('installed'):
        return
    for target, name in LAUNCH:
        original = getattr(target, name)

        def guarded(*args, _name=name, _original=original, **kwargs):
            if GUARD['on'] or GUARD['stuck']:
                GUARD['attempts'].append(_name)
                raise PermissionError(f'blocked in tests: {_name}')
            return _original(*args, **kwargs)
        setattr(target, name, guarded)
    GUARD['installed'] = True


class Isolated(unittest.TestCase):
    """No process, socket or name lookup can start, from any thread: each attempt is refused at the lowest layer and
    fails the test, even when code in a worker thread catches the refusal. Threads a test starts must be finished
    when it ends; a thread that is still running keeps the block on for the rest of the process. Bound defaults such
    as live_usage.check(ask=ask_app_server) cannot get past this."""

    def setUp(self):
        install_guard()
        threads, seen = set(threading.enumerate()), len(GUARD['attempts'])
        GUARD['on'] += 1

        def finished():
            started = [thread for thread in threading.enumerate() if thread not in threads]
            for thread in started:
                thread.join(5)
            alive = [thread.name for thread in started if thread.is_alive()]
            if alive:
                GUARD['stuck'] = True  # never lifted: the thread may still try
            GUARD['on'] -= 1
            self.assertEqual(alive, [], 'a test left a thread running; launches stay blocked for this process')
            self.assertEqual(GUARD['attempts'][seen:], [], 'a test tried to launch a process or open a socket')
        self.addCleanup(finished)


class CodexLimitBucket(Isolated):
    def setUp(self):
        super().setUp()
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
        # Also refuse the probe entry points by name, so a reached probe names itself; the refresh is a mock.
        def refuse(*args, **kwargs):
            raise AssertionError('a live probe was reached')
        for target, name in ((claude_probe, 'check_usage'), (claude_probe, '_read_usage'),
                             (live_usage, 'ask_app_server'), (antigravity, 'ask_gemini_usage'),
                             (antigravity, 'check_gemini_usage')):
            self.enterContext(patch.object(target, name, refuse))
        self.check = self.enterContext(patch.object(server, '_check_plan_usage', return_value={}))
        self.enterContext(patch.object(server, '_usage_refresh_lock', threading.Lock()))
        self.others_fresh(2000000000)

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
        live_usage._cache.update(at=1900000000 - 30, report=None, error='Codex app-server did not answer.')
        summary = server.usage_summary(now=1900000000, live_age=600, wait=False)
        self.check.assert_not_called()  # a failure is cached: no new ask in the first minute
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
        with patch.object(server, 'threading', SimpleNamespace(Thread=lambda **kw: started.append(kw) or unittest.mock.Mock())):
            summary = server.usage_summary(now=now, live_age=600, wait=False)
        self.assertEqual(len(started), 1)  # the live check is due
        self.assertEqual(started[0]['args'], (600, None))  # the normal due check, at live_age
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



T0 = 1797300000  # 2026-12-15, on the scripted clock


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class SyncThread:
    """Runs the target at start(), so a scripted clock decides every ask."""

    def __init__(self, target, args=(), daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)

    def join(self, timeout=None):
        pass


class CodexActivityRefresh(Isolated):
    """A Codex turn under a model's own limit writes no account-wide figure, but it used the account. Such a turn
    makes the live check due after CODEX_ACTIVITY_AGE (120 s) instead of live_age (600 s). Synthetic sources and a
    scripted clock; the page polls every 60 s, as usePolling does."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(server.accounts, 'summary', return_value={}))
        self.enterContext(patch.object(server.claude_probe, 'usage_status', return_value=(2000000000, None)))
        self.enterContext(patch.object(server.antigravity, 'gemini_usage_available', return_value=False))
        self.enterContext(patch.object(server.claude_probe, 'check_usage', return_value={}))
        self.enterContext(patch.object(server.antigravity, 'check_gemini_usage', return_value={}))

    def simulate(self, horizon, records=(), change_at=None, fail=False, activity_age=None, poll=60, gap=(), others=None):
        """Poll from T0 to T0 + horizon. The live source reads 9% until change_at, then 10%. records are
        (time, used, limit_id) token_count lines, written when the clock reaches them. Returns the polls as
        (time, percent, reported_at, error) and the ask times. No poll runs inside gap (start, end): a hidden page.
        With others (a list), the real Claude and Gemini checks run on the same clock and each ask appends its name."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        day = root / 'codex' / 'sessions' / '2026' / '12' / '15'
        day.mkdir(parents=True)
        clock, asks = [T0], []

        def ask():
            asks.append(clock[0])
            if fail:
                raise OSError('app-server down')
            used = 10.0 if change_at is not None and clock[0] >= change_at else 9.0
            return {'rateLimits': {'primary': {'usedPercent': used, 'windowDurationMins': 10080, 'resetsAt': 2000000000}}}
        pending = sorted([(T0 - 3600, 9.0, 'codex')] + list(records))
        polls = []
        with contextlib.ExitStack() as stack:
            for target, name, value in (
                    (paths, 'CODEX', root / 'codex'), (paths, 'CACHE', root / 'cache'), (server, 'RATES_FILE', root / 'rates.json'),
                    (live_usage, '_cache', {}), (live_usage, 'time', SimpleNamespace(time=lambda: clock[0])),
                    (live_usage.check, '__defaults__', (None, ask)), (server, '_check_plan_usage', REAL_CHECK),
                    (server, 'threading', SimpleNamespace(Thread=SyncThread)), (server, '_usage_refresh_lock', threading.Lock()),
                    (server, 'CODEX_ACTIVITY_AGE', activity_age or server.CODEX_ACTIVITY_AGE)):
                stack.enter_context(patch.object(target, name, value))
            if others is not None:
                scripted = SimpleNamespace(time=lambda: clock[0])
                for target, name, value in (
                        (server.claude_probe, 'check_usage', REAL_CLAUDE), (server.claude_probe, 'usage_status', REAL_CLAUDE_STATUS),
                        (server.claude_probe, 'time', scripted), (server.claude_probe, '_usage', {'at': 0, 'report': None, 'error': None}),
                        (server.claude_probe, '_read_usage', lambda: others.append('claude') or (None, None, 'test')),
                        (server.claude_probe.saved_accounts, 'switched_at', lambda agent: 0),
                        (server.antigravity, 'check_gemini_usage', REAL_GEMINI), (server.antigravity, 'time', scripted),
                        (server.antigravity, '_gemini_usage_cache', {}), (server.antigravity, 'gemini_usage_report', lambda: None),
                        (server.antigravity, 'gemini_usage_available', lambda: True),
                        (REAL_GEMINI, '__defaults__', (None, lambda: others.append('gemini'), None))):
                    stack.enter_context(patch.object(target, name, value))
            for now in range(T0, T0 + horizon + 1, poll):
                if gap and gap[0] <= now < gap[1]:
                    continue
                clock[0] = now
                while pending and pending[0][0] <= now:
                    stamp, used, limit_id = pending.pop(0)
                    with (day / 'rollout-a.jsonl').open('a') as stream:
                        stream.write(json.dumps(token_count(iso(stamp), used, limit_id)) + '\n')
                summary = server.usage_summary(now=now, live_age=600, wait=False)
                codex = summary['codex']
                polls.append((now, codex['windows'][0]['percent'], codex['reported_at'], summary['live_errors'].get('codex')))
        return polls, asks

    def lag(self, change_at, **options):
        """Seconds from a turn that changed the account figure (and wrote only another limit's record) until the
        sidebar shows it."""
        polls, _ = self.simulate(change_at - T0 + 1500, records=[(change_at, 40.0, 'codex_bengalfox')],
                                 change_at=change_at, **options)
        return next(now for now, percent, _, _ in polls if now >= change_at and percent == 10.0) - change_at

    def test_worst_case_lag_after_other_model_turn(self):
        phases = range(T0 + 1, T0 + 1201, 7)  # every phase of the 60 s poll and the 600 s check
        old = max(self.lag(change, activity_age=600) for change in phases)  # 600 = no activity rule
        new = max(self.lag(change) for change in phases)
        self.assertGreaterEqual(old, 600)
        self.assertLessEqual(old, 660)
        self.assertLessEqual(new, 180)  # measured 179 s; the old code measured 659 s

    def test_idle_and_old_activity_add_no_asks(self):
        for records in ((), [(T0 - 1800, 40.0, 'codex_bengalfox')]):
            with self.subTest(records=records):
                _, old = self.simulate(10800, records, activity_age=600)
                _, new = self.simulate(10800, records)
                self.assertEqual(new, old)
                self.assertEqual(len(new), 19)  # one ask per 600 s

    def test_account_wide_record_needs_no_ask(self):
        records = [(T0 + 700, 40.0, 'codex_bengalfox'), (T0 + 710, 9.5, 'codex')]
        polls, asks = self.simulate(1500, records)
        self.assertEqual(asks, [T0, T0 + 600, T0 + 1200])
        self.assertIn((T0 + 720, 9.5, T0 + 710, None), polls)

    def test_continuous_activity_is_bounded(self):
        records = [(T0 + second, 40.0, 'codex_bengalfox') for second in range(30, 3600, 30)]
        _, old = self.simulate(3600, records, activity_age=600)
        _, new = self.simulate(3600, records)
        self.assertEqual(len(old), 7)
        self.assertLessEqual(len(new), 3600 // 120 + 1)
        self.assertTrue(all(later - earlier >= 120 for earlier, later in zip(new, new[1:])))

    def test_activity_adds_no_claude_or_gemini_asks(self):
        records = [(T0 + second, 40.0, 'codex_bengalfox') for second in range(30, 3600, 30)]
        old_others, new_others = [], []
        _, old = self.simulate(3600, records, activity_age=600, others=old_others)
        _, new = self.simulate(3600, records, others=new_others)
        self.assertGreater(len(new), len(old))  # the Codex check did run sooner
        for name in ('claude', 'gemini'):
            self.assertEqual(new_others.count(name), old_others.count(name), name)  # both keep their own 600 s gate
            self.assertEqual(new_others.count(name), 7, name)

    def test_hidden_page_asks_nothing_and_catches_up_on_return(self):
        change = T0 + 700
        polls, asks = self.simulate(3000, records=[(change, 40.0, 'codex_bengalfox')], change_at=change,
                                    gap=(T0 + 300, T0 + 2400))
        self.assertEqual(asks, [T0, T0 + 2400, T0 + 3000])  # none while hidden; one on return; it covers the old turn, so 600 s again
        back = [poll for poll in polls if poll[0] >= T0 + 2400]
        self.assertEqual(back[0], (T0 + 2400, 9.0, T0, None))  # first poll back: the old figure with its own time
        self.assertEqual(back[1], (T0 + 2460, 10.0, T0 + 2400, None))  # the next poll shows the new figure

    def test_failing_check_keeps_backoff_and_true_time(self):
        records = [(T0 + second, 40.0, 'codex_bengalfox') for second in range(30, 3600, 30)]
        polls, asks = self.simulate(3600, records, fail=True)
        # Retries after 60, 120, 240 and 480 s, then every 600 s; activity never shortens that.
        self.assertEqual([at - T0 for at in asks], [0, 60, 180, 420, 900, 1500, 2100, 2700, 3300])
        for now, percent, reported_at, error in polls:
            self.assertEqual((percent, reported_at), (9.0, T0 - 3600))  # the old figure keeps its own time
            if now > T0:  # the first poll starts the first ask
                self.assertEqual(error, 'The live Codex check failed: app-server down')

    def test_concurrent_polls_make_one_ask(self):
        clock, asks, release, asking, workers = [T0 + 200], [], threading.Event(), threading.Event(), []

        def ask():
            asks.append(clock[0])
            asking.set()
            release.wait(5)
            return {'rateLimits': {'primary': {'usedPercent': 10.0, 'windowDurationMins': 10080, 'resetsAt': 2000000000}}}

        class Worker(threading.Thread):
            def __init__(self, **options):
                super().__init__(**options)
                self.job = options.get('target')
                workers.append(self)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        day = root / 'codex' / 'sessions' / '2026' / '12' / '15'
        day.mkdir(parents=True)
        (day / 'rollout-a.jsonl').write_text(json.dumps(token_count(iso(T0 + 150), 40.0, 'codex_bengalfox')) + '\n')
        for target, name, value in (
                (paths, 'CODEX', root / 'codex'), (paths, 'CACHE', root / 'cache'), (server, 'RATES_FILE', root / 'rates.json'),
                (live_usage, 'time', SimpleNamespace(time=lambda: clock[0])), (live_usage.check, '__defaults__', (None, ask)),
                (server, '_check_plan_usage', REAL_CHECK), (server, '_usage_refresh_lock', threading.Lock()),
                (server, 'threading', SimpleNamespace(Thread=Worker))):
            self.enterContext(patch.object(target, name, value))
        report = live_usage.snapshot([live_usage.codex_window(10080, 9.0, 2000000000, label='primary')], T0, 'live')
        server.plan_usage.save('codex', report)
        self.enterContext(patch.object(live_usage, '_cache', {'at': T0, 'report': report, 'error': None}))
        pollers = [threading.Thread(target=server.usage_summary, kwargs={'now': T0 + 200, 'live_age': 600, 'wait': False})
                   for _ in range(8)]
        try:
            for poller in pollers:
                poller.start()
            self.assertTrue(asking.wait(5))
            for poller in pollers:
                poller.join(5)
            server.usage_summary(now=T0 + 230, live_age=600, wait=False)  # while the ask runs
        finally:
            release.set()
            for worker in workers:
                worker.join(5)
        self.assertEqual(asks, [T0 + 200])
        self.assertEqual(len([worker for worker in workers if worker.job is server._refresh_plan_usage]), 1)
        clock[0] = T0 + 260
        summary = server.usage_summary(now=T0 + 260, live_age=600, wait=False)  # new figure; the next ask waits 120 s
        for worker in workers:
            worker.join(5)
        self.assertEqual(asks, [T0 + 200])
        self.assertEqual((summary['codex']['windows'][0]['percent'], summary['codex']['reported_at']), (10.0, T0 + 200))

if __name__ == '__main__':
    unittest.main()

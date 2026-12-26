import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from concurrent.futures import ThreadPoolExecutor
from threading import Condition, Event, Semaphore
import unittest
from unittest import mock

from own_time import own_time
import server


class Fake:
    """A handler with only what respond() reads, so the test does not open a socket."""
    def __init__(self, command, path):
        self.command, self.path, self.sent = command, path, []
        self.wfile = mock.Mock()
    send_response = lambda self, status: self.sent.append(status)
    send_header = lambda self, *args: None
    end_headers = lambda self: None


class SessionsCacheTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(server, 'SESSIONS_CACHE', [10 ** 9, ['old']]))
        self.enterContext(mock.patch.object(server, 'SESSIONS_GENERATION', [0]))

    def respond(self, command, path, status=200):
        server.Handler.respond(Fake(command, path), status, {})

    def test_split_and_close_expire_the_list(self):
        for command, path in (('POST', '/mobile/api/split'), ('DELETE', '/mobile/api/session'), ('POST', '/mobile/api/fork')):
            server.SESSIONS_CACHE[0] = 10 ** 9
            self.respond(command, path, 201)
            self.assertEqual(server.SESSIONS_CACHE[0], 0.0, path)

    def test_other_writes_and_failures_keep_it(self):
        self.respond('POST', '/mobile/api/prefs')
        self.respond('POST', '/mobile/api/split', 400)
        self.respond('GET', '/mobile/api/sessions')
        self.assertEqual(server.SESSIONS_CACHE[0], 10 ** 9)


class SessionsRefreshTest(unittest.TestCase):
    def setUp(self):
        self.old, self.new = [{'id': '%1'}], [{'id': '%2'}]
        self.enterContext(mock.patch.object(server, 'SESSIONS_CACHE', [98.0, self.old]))
        self.enterContext(mock.patch.object(server, 'SESSIONS_GENERATION', [0]))
        self.enterContext(mock.patch.object(server, 'SESSIONS_LOCK', Condition()))
        self.enterContext(mock.patch.object(server, 'SESSIONS_REFRESHING', False))
        self.enterContext(mock.patch.object(server, 'SESSIONS_SCANS', [0]))
        self.enterContext(mock.patch.object(server, 'SESSIONS_LATEST', [0, []]))
        self.enterContext(own_time(server, monotonic=lambda: 100.0))
        self.apply = self.enterContext(mock.patch.object(server.window_size, 'apply'))

    def test_readers_share_previous_list_while_one_thread_rebuilds(self):
        entered, release = Event(), Event()

        def discover():
            entered.set()
            if not release.wait(10):
                raise AssertionError('Test did not release discovery')
            return self.new

        with mock.patch.object(server, 'fresh_sessions', side_effect=discover) as build, ThreadPoolExecutor(4) as pool:
            leader = pool.submit(server.sessions)
            try:
                self.assertTrue(entered.wait(2))
                followers = [pool.submit(server.choose, '%1') for _ in range(3)]
                for follower in followers:
                    self.assertIs(follower.result(2), self.old[0])
                build.assert_called_once_with()
                self.apply.assert_not_called()
            finally:
                release.set()
            self.assertIs(leader.result(2), self.new)
        self.assertIs(server.sessions(), self.new)
        self.apply.assert_called_once_with(server.subprocess.run, entries=self.new)

    def test_forget_discards_an_inflight_scan_and_waits_for_the_new_list(self):
        obsolete = [{'id': '%3'}]
        entered, release, waiting = Event(), Event(), Event()

        def discover():
            entered.set()
            if not release.wait(10):
                raise AssertionError('Test did not release discovery')
            return obsolete

        wait = server.SESSIONS_LOCK.wait

        def signal_wait():
            waiting.set()
            return wait()

        results = iter([discover, lambda: self.new])
        with mock.patch.object(server, 'fresh_sessions', side_effect=lambda: next(results)()) as build, \
                mock.patch.object(server.SESSIONS_LOCK, 'wait', side_effect=signal_wait), ThreadPoolExecutor(3) as pool:
            leader = pool.submit(server.sessions)
            try:
                self.assertTrue(entered.wait(2))
                # Use the normal response hook that invalidates the cache after a tmux write.
                pool.submit(server.Handler.respond, Fake('POST', '/mobile/api/split'), 201, {}).result(2)
                after_write = pool.submit(server.sessions)
                self.assertTrue(waiting.wait(2))
                self.assertFalse(after_write.done())
            finally:
                release.set()
            self.assertIs(after_write.result(2), self.new)
            self.assertIs(leader.result(2), obsolete)  # It asked before the write.
        self.assertEqual(build.call_count, 2)
        self.assertEqual(server.SESSIONS_GENERATION, [1])
        self.apply.assert_called_once_with(server.subprocess.run, entries=self.new)

    def test_old_or_missing_lists_and_pane_identity_wait_for_the_scan(self):
        for at, lookup in ((0.0, server.sessions), (95.0, server.sessions),
                           (98.0, lambda: server.pane_identity('%2'))):
            with self.subTest(at=at), ThreadPoolExecutor(2) as pool:
                server.SESSIONS_CACHE[:] = [at, self.old]
                entered, release, waiting = Event(), Event(), Event()
                new = [{**self.new[0], 'agent': 'codex', 'owner_pid': 8, 'process_start': 12, 'thread': 'chat'}]

                def discover():
                    entered.set()
                    if not release.wait(10):
                        raise AssertionError('Test did not release discovery')
                    return new

                wait = server.SESSIONS_LOCK.wait

                def signal_wait():
                    waiting.set()
                    return wait()

                with mock.patch.object(server, 'fresh_sessions', side_effect=discover) as build, \
                        mock.patch.object(server.SESSIONS_LOCK, 'wait', side_effect=signal_wait):
                    leader = pool.submit(server.sessions)
                    try:
                        self.assertTrue(entered.wait(2))
                        follower = pool.submit(lookup)
                        self.assertTrue(waiting.wait(2))
                        self.assertFalse(follower.done())
                    finally:
                        release.set()
                    self.assertIs(leader.result(2), new)
                    expected = new if lookup is server.sessions else ('codex', 8, 12, 'chat')
                    self.assertEqual(follower.result(2), expected)
                    build.assert_called_once_with()

    def test_current_sessions_use_a_list_under_one_second_old_during_a_scan(self):
        # auto_resume scans most of the time; a send must not wait for it while the list is within the 1 s freshness.
        server.SESSIONS_CACHE[:] = [99.5, self.old]
        entered, release = Event(), Event()

        def discover():
            entered.set()
            if not release.wait(10):
                raise AssertionError('Test did not release discovery')
            return self.new

        with mock.patch.object(server, 'fresh_sessions', side_effect=discover) as build, ThreadPoolExecutor(2) as pool:
            leader = pool.submit(server.sessions, refresh=True)
            try:
                self.assertTrue(entered.wait(2))
                self.assertIs(pool.submit(server.current_sessions).result(2), self.old)
                self.assertIs(pool.submit(server.choose, '%1', allow_stale=False).result(2), self.old[0])
            finally:
                release.set()
            self.assertIs(leader.result(2), self.new)
            build.assert_called_once_with()

    def test_auto_resume_reads_fresh_even_with_a_warm_list_without_invalidating(self):
        server.SESSIONS_CACHE[0] = 99.5

        def discover():
            self.assertEqual(server.SESSIONS_CACHE, [99.5, self.old])
            self.assertEqual(server.SESSIONS_GENERATION, [0])
            return self.new

        def tick(*, entries, on_change, **kwargs):
            self.assertIs(entries(), self.new)
            self.assertEqual(server.SESSIONS_GENERATION, [0])
            self.assertEqual(server.SESSIONS_CACHE, [100.0, self.new])
            on_change()
            self.assertEqual(server.SESSIONS_GENERATION, [1])
            self.assertEqual(server.SESSIONS_CACHE[0], 0.0)

        with mock.patch.object(server.auto_resume, 'watch', side_effect=tick), \
                mock.patch.object(server, 'fresh_sessions', side_effect=discover) as build:
            server.watch_auto_resume()
            build.assert_called_once_with()

    def test_waiters_share_one_scan_when_scans_outlast_the_cache(self):
        clock, waiting = [100.0], Semaphore(0)
        server.SESSIONS_CACHE[:] = [0.0, []]
        entered, release = Event(), Event()

        def discover():
            entered.set()
            if not release.wait(10):
                raise AssertionError('Test did not release discovery')
            clock[0] += 50
            return [{'id': f'%{clock[0]}'}]

        def monotonic():  # Every look at the clock is later than the one-second cache allows.
            clock[0] += 5
            return clock[0]

        wait = server.SESSIONS_LOCK.wait

        def signal_wait():
            waiting.release()
            return wait()

        with own_time(server, monotonic=monotonic), \
                mock.patch.object(server, 'fresh_sessions', side_effect=discover) as build, \
                mock.patch.object(server.SESSIONS_LOCK, 'wait', side_effect=signal_wait), ThreadPoolExecutor(9) as pool:
            callers = [pool.submit(server.current_sessions)]
            try:
                self.assertTrue(entered.wait(2))
                callers += [pool.submit(server.current_sessions) for _ in range(8)]
                for _ in range(8):
                    self.assertTrue(waiting.acquire(timeout=2))
            finally:
                release.set()
            for caller in callers:
                self.assertTrue(caller.result(5))
        self.assertEqual(build.call_count, 2)

    def test_failed_discovery_releases_the_slot(self):
        with mock.patch.object(server, 'fresh_sessions', side_effect=[RuntimeError('discovery failed'), []]) as build:
            with self.assertRaisesRegex(RuntimeError, 'discovery failed'):
                server.sessions()
            self.assertEqual(server.sessions(), [])
            self.assertEqual(server.sessions(), [])
            self.assertEqual(build.call_count, 2)


if __name__ == '__main__':
    unittest.main()

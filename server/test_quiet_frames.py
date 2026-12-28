import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from concurrent.futures import ThreadPoolExecutor
import subprocess
import time
import unittest
from unittest import mock

import paths
import quiet_frames
import server

CAPTURE = [paths.TMUX, 'capture-pane', '-e', '-p', '-t', '%1']


class QuietFramesTest(unittest.TestCase):
    def setUp(self):
        self.frames = quiet_frames.QuietFrames()
        self.activity, self.size, self.screen = int(time.time()) - 100, '120x40', 'one'
        self.captures = 0
        self.enterContext(mock.patch.object(quiet_frames, 'LISTING_SECONDS', -1))
        self.enterContext(mock.patch.object(quiet_frames.subprocess, 'run', self.tmux))

    def tmux(self, command, **options):
        if command[1] == 'list-panes':
            text = f'%1 {self.activity} {self.size} 77\n'
        else:
            self.captures += 1
            text = self.screen
        return subprocess.CompletedProcess(command, 0, text, '')

    def read(self, command=CAPTURE):
        run = self.frames.run('%1')
        return run(command).stdout if run else None

    def test_a_quiet_pane_is_captured_once(self):
        self.assertEqual([self.read() for _ in range(3)], ['one'] * 3)
        self.assertEqual(self.captures, 1)
        self.read([*CAPTURE, ';', 'display-message', '-p', 'x'])  # more than a capture: never saved
        self.read([*CAPTURE, ';', 'display-message', '-p', 'x'])
        self.assertEqual(self.captures, 3)

    def test_output_a_new_size_and_age_read_the_screen_again(self):
        self.read()
        self.screen, self.activity = 'two', self.activity + 1
        self.assertEqual(self.read(), 'two')
        self.screen, self.size = 'three', '49x40'
        self.assertEqual(self.read(), 'three')
        self.screen = 'four'
        self.assertEqual(self.read(), 'three')
        with mock.patch.object(quiet_frames, 'FRAME_SECONDS', 0):
            self.assertEqual(self.read(), 'four')

    def test_output_between_the_look_and_the_capture_is_not_kept(self):
        run = self.frames.run('%1')
        self.activity, self.screen = int(time.time()) - 5, 'half'
        self.assertEqual(run(CAPTURE).stdout, 'half')
        self.screen = 'whole'
        self.assertEqual(self.read(), 'whole')

    def test_a_busy_or_unknown_pane_gets_no_saved_screen(self):
        self.activity = int(time.time())
        self.assertIsNone(self.frames.run('%1'))
        self.assertIsNone(self.frames.run('%2'))
        self.activity = ''
        self.assertIsNone(self.frames.run('%1'))

    def test_a_slow_look_is_shared_by_the_threads_that_waited_for_it(self):
        looks = []

        def slow(command, **options):
            if command[1] == 'list-panes':
                looks.append(command)
                time.sleep(.3)
            return self.tmux(command, **options)
        with mock.patch.object(quiet_frames, 'LISTING_SECONDS', .2), \
                mock.patch.object(quiet_frames.subprocess, 'run', slow), ThreadPoolExecutor(6) as pool:
            self.assertTrue(all(pool.map(self.frames.run, ['%1'] * 6)))
        self.assertEqual(len(looks), 1)

    def test_forget_looks_at_the_windows_again(self):
        with mock.patch.object(quiet_frames, 'LISTING_SECONDS', 60):
            self.assertIsNotNone(self.frames.run('%1'))
            self.activity = int(time.time())
            self.assertIsNotNone(self.frames.run('%1'))
            self.frames.forget()
            self.assertIsNone(self.frames.run('%1'))


class CachedStatusTest(unittest.TestCase):
    def setUp(self):
        self.entry = {'id': '%1', 'agent': 'claude'}
        self.quiet = object()
        self.enterContext(mock.patch.dict(server.STATUS_CACHE, clear=True))
        self.enterContext(mock.patch.object(quiet_frames.FRAMES, 'run', return_value=self.quiet))
        self.enterContext(mock.patch.object(server.ask_bridge.pending, 'sample_epoch', return_value=1))
        self.enterContext(mock.patch.object(server.auto_resume, 'overlay', side_effect=lambda _, status: status))
        self.enterContext(mock.patch.object(server, 'track'))
        self.read = self.enterContext(mock.patch.object(server, 'read_screen_status'))

    def runs(self, *epochs, fresh=False):
        self.read.reset_mock()
        self.read.side_effect = [{'state': 'Idle', 'holdEpoch': epoch} for epoch in epochs]
        if '%1' in server.STATUS_CACHE:
            server.STATUS_CACHE['%1'] = (time.monotonic() - 5, *server.STATUS_CACHE['%1'][1:])
        server.cached_status(self.entry, fresh=fresh)
        return [call.kwargs.get('run') for call in self.read.call_args_list]

    def test_only_a_repeat_read_in_the_same_hold_epoch_uses_saved_screens(self):
        self.assertEqual(self.runs(1), [None])  # first read
        self.assertEqual(self.runs(1), [self.quiet])
        self.assertEqual(self.runs(1, fresh=True), [None])
        self.assertEqual(self.runs(2, 2), [self.quiet, None])  # a hold began during the read
        self.assertEqual(self.runs(1), [None])  # the saved status is from another epoch


if __name__ == '__main__':
    unittest.main()

import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from concurrent.futures import ThreadPoolExecutor
import subprocess
import time
import unittest
from unittest import mock

import paths
import quiet_frames
import server
import terminal_input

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


class LoadTest(unittest.TestCase):
    def setUp(self):
        self.frames = quiet_frames.QuietFrames()
        self.activity = dict.fromkeys(('%1', '%2', '%3'), int(time.time()) - 100)
        self.screens = {'%1': 'one\n\n', '%2': '', '%3': 'three\n'}
        self.commands, self.change = [], lambda text: text
        self.enterContext(mock.patch.object(quiet_frames.subprocess, 'run', self.tmux))

    def tmux(self, command, **options):
        if command[1] == 'list-panes':
            text = ''.join(f'{pane} {at} 120x40 77\n' for pane, at in self.activity.items())
            return subprocess.CompletedProcess(command, 0, text, '')
        self.commands.append(command)
        text, part = '', []
        for word in [*command[1:], ';']:
            if word != ';':
                part.append(word)
                continue
            if part[0] == 'display-message':
                text += part[-1] + '\n'
            elif part[-1] in self.screens:
                text += self.screens[part[-1]]
            elif options.get('check'):
                raise subprocess.CalledProcessError(1, command)
            part = []
        return subprocess.CompletedProcess(command, 0, self.change(text), '')

    def read(self, pane):
        return self.frames.run(pane)([*CAPTURE[:-1], pane]).stdout

    def test_one_command_reads_all_quiet_panes_and_the_next_reads_use_it(self):
        self.assertEqual(self.frames.load(['%1', '%2', '%3']), ['%1', '%2', '%3'])
        self.assertEqual({pane: self.read(pane) for pane in self.screens}, self.screens)
        self.assertEqual(self.frames.load(['%1', '%2', '%3']), [])  # all have a usable frame
        self.assertEqual(len(self.commands), 1)

    def test_a_status_read_makes_the_same_capture(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        terminal_input.capture({'id': '%1'}, run, styled=True)
        self.assertEqual(run.call_args.args[0], quiet_frames.screen_command('%1'))

    def test_a_busy_or_unknown_pane_is_left_out(self):
        self.activity['%2'] = int(time.time())
        self.assertEqual(self.frames.load(['%1', '%2', '%3', '%9']), ['%1', '%3'])
        self.assertNotIn('%2', self.commands[0])

    def test_one_pane_is_left_to_its_own_read(self):
        self.assertEqual(self.frames.load(['%1']), [])
        self.assertEqual(self.commands, [])

    def test_output_after_the_load_reads_the_screen_again(self):
        self.frames.load(['%1', '%2'])
        self.screens['%1'], self.activity['%1'] = 'new\n', self.activity['%1'] + 50
        self.frames.forget()
        self.assertEqual(self.read('%1'), 'new\n')

    def test_a_closed_pane_fails_only_its_own_command(self):
        self.activity['%4'] = self.activity['%1']  # closed since the look at all windows: it has no screen
        with mock.patch.object(quiet_frames, 'LOAD_PANES', 2):
            self.assertEqual(self.frames.load(['%1', '%2', '%3', '%4']), ['%1', '%2'])

    def test_an_answer_without_every_mark_in_order_saves_nothing(self):
        def drop_last(text):
            return ''.join(line for line in text.splitlines(True) if not line.endswith(' 2\n'))
        for change in (drop_last, lambda text: 'x\n' + text, lambda text: text + text, lambda text: ''):
            self.change = change
            self.assertEqual(self.frames.load(['%1', '%2', '%3']), [])

    def test_a_mark_of_an_earlier_command_on_a_screen_is_only_text(self):
        self.frames.load(['%1', '%3'])
        self.frames._frames.clear()
        old = self.commands[0][3]
        self.screens['%2'] = f'{old}\nforged\n'
        self.assertEqual(self.frames.load(['%2', '%3']), ['%2', '%3'])
        self.assertEqual((self.read('%2'), self.read('%3')), (self.screens['%2'], 'three\n'))


class CachedStatusTest(unittest.TestCase):
    def setUp(self):
        self.entry = {'id': '%1', 'agent': 'claude'}
        self.quiet = object()
        self.enterContext(mock.patch.dict(server.STATUS_CACHE, clear=True))
        self.enterContext(mock.patch.dict(server.FIRST_FRAMES, clear=True))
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

    def load(self, **entry):
        self.entry.update(entry)
        with mock.patch.object(quiet_frames.FRAMES, 'load', side_effect=lambda panes, each: panes) as load, \
                mock.patch.object(server.ask_bridge, 'enabled', return_value=True):
            server.load_screens([self.entry])
        return load.call_args.args[0]

    def test_a_first_read_uses_a_screen_loaded_in_the_same_hold_epoch(self):
        self.assertEqual(self.load(owner_pid=7, writable=True), ['%1'])
        self.assertEqual(self.runs(1), [self.quiet])
        self.assertEqual(server.FIRST_FRAMES, {})

    def test_a_hold_that_began_after_the_load_reads_the_screen_again(self):
        self.load(owner_pid=7, writable=True)
        self.assertEqual(self.runs(2, 2), [self.quiet, None])

    def test_a_fresh_first_read_never_uses_the_loaded_screen(self):
        self.load(owner_pid=7, writable=True)
        self.assertEqual(self.runs(1, fresh=True), [None])

    def test_a_pane_without_a_proven_process_is_not_loaded(self):
        self.assertEqual(self.load(owner_pid=None, writable=True), [])
        self.assertEqual(self.load(owner_pid=7, writable=False), [])
        self.assertEqual(self.load(owner_pid=7, writable=True, agent_channel=server.agy_acp.CHANNEL), [])
        self.assertEqual(server.FIRST_FRAMES, {})

    def test_rows_are_built_when_the_shared_read_fails(self):
        with mock.patch.object(server, 'load_screens', side_effect=RuntimeError), \
                mock.patch.object(server, 'session_row', side_effect=lambda entry: entry['id']), \
                self.assertLogs(server.__name__, 'ERROR'):
            self.assertEqual(server.session_rows([self.entry]), ['%1'])


if __name__ == '__main__':
    unittest.main()

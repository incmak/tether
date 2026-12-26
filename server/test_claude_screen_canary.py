"""B1482: the offline permission and trust card check."""
import unittest_isolated  # noqa: F401
import json
import os
import signal
import subprocess
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
from urllib.request import Request, urlopen

import claude_screen_canary as canary

SCREENS = Path(__file__).parent / 'fixtures' / 'claude_2.1.346_screens'
CARDS = {'permission': 'canary_permission', 'trust': 'trust'}


def fixture(card, width):
    return (SCREENS / f'{CARDS[card]}_{width}.ansi').read_text()


def foreign(card, width):
    """The card with a footer hint Tether does not know. Styles split the hint in the capture, so edit plain text."""
    plain = canary.terminal_input.prompt_actions.plain(fixture(card, width))
    assert 'esc to cancel' in plain
    return plain.replace('esc to cancel', 'esc to leave')


class ReadTests(unittest.TestCase):
    """The captures name other machines' folders, so the folder check is off here."""

    def setUp(self):
        patched = mock.patch.object(canary.terminal_input, 'trust_folder_ok', lambda entry, card: True)
        patched.start()
        self.addCleanup(patched.stop)

    def test_every_2_1_346_card_is_actionable(self):
        for card in CARDS:
            for width in canary.WIDTHS:
                with self.subTest(card=card, width=width):
                    self.assertEqual(canary.read(fixture(card, width), '/srv/canary'), ('approval', canary.KEYS))

    def test_every_2_1_347_card_is_actionable(self):
        """2.1.347 adds lines to the trust card ("Files here can run code…", a home-folder repository warning).
        2.1.348 draws the same cards."""
        for version in ('2.1.347', '2.1.348', '2.1.349', '2.1.351', '2.1.352', '2.1.353', '2.1.354', '2.1.355', '2.1.356', '2.1.357', '2.1.358'):
            screens = SCREENS.parent / f'claude_{version}_screens'
            for card in CARDS:
                for width in canary.WIDTHS:
                    for suffix in ('.ansi', '.txt'):
                        with self.subTest(version=version, card=card, width=width, suffix=suffix):
                            screen = (screens / f'{CARDS[card]}_{width}{suffix}').read_text()
                            self.assertEqual(canary.read(screen, '/srv/canary'), ('approval', canary.KEYS))

    def test_an_unknown_footer_is_not_actionable(self):
        for card in CARDS:
            screen = foreign(card, 120)
            with self.subTest(card=card):
                self.assertNotEqual(canary.read(screen, '/srv/canary'), ('approval', canary.KEYS))


class ReadFolderTests(unittest.TestCase):
    def test_the_trust_card_must_name_the_canary_folder(self):
        screen = (SCREENS.parent / 'claude_2.1.358_screens' / 'trust_120.txt').read_text()
        self.assertEqual(canary.read(screen, '/srv/tmp/screens-abcdefgh/trust-120'), ('approval', canary.KEYS))
        self.assertNotEqual(canary.read(screen, '/srv/other'), ('approval', canary.KEYS))


class FakeTmux:
    """Shows the start screen, then the fixture card: the permission card after the prompt is sent, the trust card at
    once. Records every tmux command."""
    START = '❯ \n? for shortcuts\n'

    def __init__(self, screens):
        self.screens, self.calls, self.width, self.card, self.sent = screens, [], None, None, False

    def __call__(self, *args, check=True):
        self.calls.append(args)
        self.sent = self.sent or args[-1:] == ('Enter',)

    def start(self, width, folder, binary):
        self.width, self.card, self.sent = width, folder.name.split('-')[0], False

    def screen(self):
        if self.card == 'permission' and not self.sent:
            return self.START
        return self.screens(self.card, self.width)

    def stop(self):
        self.calls.append(('stop', self.card, self.width))


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(canary, 'installed', return_value=('claude', '2.1.346')))

    def check(self, screens):
        tmux = FakeTmux(screens)
        clock = iter(range(0, 10_000))
        with mock.patch.object(canary, '_Tmux', lambda root, env, run: tmux):
            rows = canary.check(canary.empty(), '2.1.346', self.out, parent=self.out, wait=lambda _: None,
                                clock=lambda: next(clock))
        return rows, tmux

    def test_all_cards_pass_and_each_tmux_server_is_stopped(self):
        rows, tmux = self.check(fixture)
        self.assertEqual({key: row['status'] for key, row in rows.items()}, dict.fromkeys(canary.keys(), 'pass'))
        self.assertEqual(sum(call[0] == 'stop' for call in tmux.calls), 4)
        self.assertEqual(len(list(self.out.glob('screen-*.ansi'))), 4)
        self.assertEqual(list(self.out.glob('screens-*')), [])  # the throwaway folders are gone

    def test_a_read_only_card_is_refused_with_its_footer(self):
        rows, _ = self.check(foreign)
        self.assertEqual({row['status'] for row in rows.values()}, {'refused'})
        self.assertIn('Claude 2.1.346 at 47 columns', rows['trust-47']['reason'])
        self.assertIn('esc to leave', rows['trust-47']['reason'])

    def test_a_missing_card_is_inconclusive(self):
        clock = iter(range(0, 10_000, 5))
        tmux = FakeTmux(lambda card, width: FakeTmux.START)
        with mock.patch.object(canary, '_Tmux', lambda root, env, run: tmux):
            rows = canary.check(canary.empty(), '2.1.346', self.out, parent=self.out, wait=lambda _: None,
                                clock=lambda: next(clock))
        self.assertEqual({row['status'] for row in rows.values()}, {'inconclusive'})
        self.assertIn('did not appear', rows['permission-120']['reason'])

    def test_an_unknown_installed_version_starts_nothing(self):
        with mock.patch.object(canary, 'installed', return_value=('claude', None)), \
                mock.patch.object(canary, '_Tmux') as tmux:
            rows = canary.check(canary.empty(), '2.1.346', self.out)
        tmux.assert_not_called()
        self.assertEqual({row['status'] for row in rows.values()}, {'inconclusive'})

    def test_a_refusal_names_the_installed_version(self):
        self.enterContext(mock.patch.object(canary, 'installed', return_value=('claude', '2.1.347')))
        rows, _ = self.check(foreign)
        self.assertIn('Claude 2.1.347 at 47 columns', rows['trust-47']['reason'])

    def test_the_tmux_socket_fits_a_unix_address_under_a_long_work_folder(self):
        deep = self.out / ('w' * 120)
        deep.mkdir()
        seen = {}

        def make(root, env, run):
            seen.update(env)
            return FakeTmux(fixture)
        with mock.patch.object(canary, '_Tmux', make):
            canary.check(canary.empty(), '2.1.346', self.out, parent=deep, wait=lambda _: None)
        self.assertLess(len(f"{seen['TMUX_TMPDIR']}/tmux-4294967295/tether-screens-4194304".encode()), 108)
        self.assertFalse(Path(seen['TMUX_TMPDIR']).exists())  # removed afterwards

    def test_another_approval_card_is_not_counted(self):  # r1 #4
        other = (Path(__file__).parent / 'fixtures').rglob('approval-read-outside.ansi')
        screen = next(other).read_text()
        rows, _ = self.check(lambda card, width: screen if card == 'permission' else fixture(card, width))
        self.assertEqual(rows['permission-120']['status'], 'inconclusive')
        self.assertIn('not the one this check opened', rows['permission-120']['reason'])

    def test_a_failed_shutdown_never_passes(self):  # r1 #3
        tmux = FakeTmux(fixture)
        tmux.stop = mock.Mock(side_effect=[None, None, None, subprocess.TimeoutExpired('tmux', 5)])
        with mock.patch.object(canary, '_Tmux', lambda root, env, run: tmux):
            rows = canary.check(canary.empty(), '2.1.346', self.out, parent=self.out, wait=lambda _: None)
        self.assertNotEqual({row['status'] for row in rows.values()}, {'pass'})
        self.assertIn('Could not stop', rows['trust-47']['reason'])

    def test_a_setup_failure_leaves_no_folder(self):  # r1 #2
        before = set(Path('/tmp').glob('tsc-*'))
        with mock.patch.object(canary, 'ThreadingHTTPServer', side_effect=OSError('bind')):
            rows = canary.check(canary.empty(), '2.1.346', self.out, parent=self.out)
        self.assertEqual({row['status'] for row in rows.values()}, {'inconclusive'})
        self.assertEqual(list(self.out.glob('screens-*')), [])
        self.assertEqual(set(Path('/tmp').glob('tsc-*')), before)

    def test_sigterm_cleans_up_then_propagates(self):  # r1 #1
        tmux = FakeTmux(fixture)

        def term(width, folder, binary):
            os.kill(os.getpid(), signal.SIGTERM)
        tmux.start = term
        with mock.patch.object(canary, '_Tmux', lambda root, env, run: tmux), \
                self.assertRaises(canary.Terminated):
            canary.check(canary.empty(), '2.1.346', self.out, parent=self.out, wait=lambda _: None)
        self.assertIn(('stop', None, None), tmux.calls)
        self.assertEqual(list(self.out.glob('screens-*')), [])
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

    def test_a_failed_api_start_does_not_hang(self):  # r2 #1
        with mock.patch.object(canary.threading.Thread, 'start', side_effect=RuntimeError('no thread')):
            rows = canary.check(canary.empty(), '2.1.346', self.out, parent=self.out)
        self.assertEqual({row['status'] for row in rows.values()}, {'inconclusive'})
        self.assertEqual(list(self.out.glob('screens-*')), [])

    def test_the_canary_command_above_another_card_does_not_count(self):  # r2 #3
        def screen(card, width):
            if card == 'trust':
                return fixture(card, width)
            other = (SCREENS / f'bash_permission_{width}.ansi').read_text()
            return f'> {canary.COMMAND}\n' + other
        rows, _ = self.check(screen)
        self.assertEqual(rows['permission-47']['status'], 'inconclusive')

    def test_the_installed_version_is_on_every_row(self):  # r2 #6
        rows, _ = self.check(fixture)
        self.assertEqual({row['version'] for row in rows.values()}, {'2.1.346'})

    def test_no_key_goes_to_a_partly_drawn_startup_card(self):  # r3 #1
        partial = canary.terminal_input.prompt_actions.plain(fixture('trust', 120)).split('No, exit')[0] + '❯ No, exit\n'
        tmux = FakeTmux(lambda card, width: partial)
        tmux.screen = lambda: partial
        clock = iter(range(0, 10_000, 5))
        with mock.patch.object(canary, '_Tmux', lambda root, env, run: tmux):
            rows = canary.check(canary.empty(), '2.1.346', self.out, parent=self.out, wait=lambda _: None,
                                clock=lambda: next(clock))
        self.assertFalse([call for call in tmux.calls if call[0] == 'send-keys'])
        self.assertIn('idle prompt', rows['permission-120']['reason'])

    def test_a_longer_command_is_not_the_canary_card(self):  # r3 #4
        def screen(card, width):
            plain = canary.terminal_input.prompt_actions.plain(fixture(card, width))
            return plain.replace(canary.COMMAND, canary.COMMAND + ' && echo ok') if card == 'permission' else plain
        rows, _ = self.check(screen)
        self.assertEqual(rows['permission-120']['status'], 'inconclusive')


class RedactTests(unittest.TestCase):
    def test_a_wrapped_styled_path_is_replaced(self):  # r2 #5
        path = '/srv/user/.tether/claude-canary/work-b1482-probe/screens-abcdefgh'
        for width in canary.WIDTHS:
            text = canary.redact(fixture('trust', width), ((path, '~/work'),))
            with self.subTest(width=width):
                self.assertNotIn('abcdefgh', canary.terminal_input.prompt_actions.plain(text))


class StopTests(unittest.TestCase):
    def test_the_server_is_killed_when_the_process_tree_cannot_be_read(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        tmux = canary._Tmux(Path('/nonexistent'), {}, run)
        tmux.pids, tmux.socket = [canary.task_process.Process(1, 1)], 'tether-screens-test-1'
        with mock.patch.object(canary, '_alive', return_value=True), \
                mock.patch.object(canary.task_process, 'children', side_effect=OSError):
            with self.assertRaises(OSError):
                tmux.stop()
        self.assertIn('kill-server', run.call_args.args[0])

    def test_a_failed_kill_server_raises(self):  # r2 #2, r3 #2
        for stderr in ('lost server', 'error connecting to /tmp/tsc-x/tmux-1000/s (Permission denied)'):
            run = mock.Mock(return_value=subprocess.CompletedProcess([], 1, '', stderr))
            tmux = canary._Tmux(Path('/nonexistent'), {}, run)
            tmux.socket = 'tether-screens-test-1'
            with self.subTest(stderr=stderr), self.assertRaises(RuntimeError):
                tmux.stop()


class ApiTests(unittest.TestCase):
    def test_one_bash_call_for_the_canary_prompt_then_text(self):
        api = canary.ThreadingHTTPServer(('127.0.0.1', 0), canary._Api)
        api.used = False
        threading.Thread(target=api.serve_forever, daemon=True).start()
        self.addCleanup(api.server_close)
        self.addCleanup(api.shutdown)

        def post(body):
            request = Request(f'http://127.0.0.1:{api.server_port}/v1/messages', json.dumps(body).encode(),
                              {'Content-Type': 'application/json'})
            with urlopen(request, timeout=5) as reply:
                return reply.read().decode()
        turn = {'tools': [{'name': 'Bash'}], 'messages': [{'role': 'user', 'content': canary.PROMPT}]}
        self.assertIn(json.dumps(canary.COMMAND)[1:-1], post(turn))
        self.assertNotIn('tool_use', post(turn))  # once only
        self.assertNotIn('tool_use', post({'messages': [{'role': 'user', 'content': 'title this'}]}))


if __name__ == '__main__':
    unittest.main()

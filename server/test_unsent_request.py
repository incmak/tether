"""An old review request that stays in, or returns to, a reviewer's input box: Antigravity (B1688) and Claude (B1049)."""
import unittest_isolated  # noqa: F401
from pathlib import Path
import re
import subprocess
import tempfile
import threading
from collections import deque
import unittest
from unittest.mock import Mock, patch

from own_time import own_time
import review_links
import send_timing
import server
import terminal_input as terminal

FIXTURES = Path(__file__).parent / 'fixtures' / 'antigravity_1.6.4_unsent_request'
CACHE = Path('/srv/b1688-examples/home-cache/mobile-tmux')  # the prompt-file folder on the captured screens


def screen(name, folder=FIXTURES):
    return (folder / f'{name}.ansi').read_text(encoding='utf-8')


def request(request_id, worker='%7'):
    return (f'[Tether review] The Claude tab “B1 a “quoted” name” ({worker}) finished a turn. {review_links.INTRO} '
            f'Review id: {request_id}. Its last reply:\n\nDone.\n\nTranscript: /srv/t.jsonl')


class UnsentRequestTests(unittest.TestCase):
    entry = {'id': '%9', 'agent': 'antigravity'}

    def setUp(self):
        self.enterContext(patch.object(terminal, 'verify'))
        now = [0]
        self.enterContext(own_time(terminal, monotonic=lambda: now[0],
                                   sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))
        self.enterContext(patch.object(review_links.paths, 'CACHE', CACHE))
        self.saved = request('01506bfc')
        self.read_file = self.enterContext(patch.object(
            review_links.injected_prompts, 'prompt_file_text', side_effect=lambda name: self.saved))
        self.empty = re.sub(r'(?s)Review id: 01506bfc.*?\.txt', '', screen('request_60x45')).replace('[Tether review request] ', '')

    def clear(self, *screens, text=None):
        """Offer the new request to a pane that shows these screens in turn; return the keys sent."""
        frames = list(screens)
        run = Mock(side_effect=lambda argv, **_: Mock(
            stdout=(frames.pop(0) if len(frames) > 1 else frames[0]) if argv[1] == 'capture-pane' else ''))
        with patch.object(review_links, 'clear_own_agy_draft',
                          side_effect=lambda entry, is_own: terminal.clear_own_agy_draft(entry, is_own, run)):
            try:
                review_links.clear_unsent_request(self.entry, text or request('aaaaaaaa'))
            finally:
                self.keys = [call.args[0][4:] for call in run.call_args_list if call.args[0][1] == 'send-keys']
        return self.keys

    def test_removes_its_own_unsent_request_with_one_key_call(self):
        for name, request_id in (('request_60x45', '01506bfc'), ('request_120x45', '151377dc')):
            with self.subTest(screen=name):
                self.saved = request(request_id)
                self.assertEqual(self.clear(screen(name), self.empty), [['C-e', 'C-u']])
        self.assertRegex(self.read_file.call_args.args[0], r'\A[0-9a-f]{32}\.txt\Z')

    def test_a_folder_note_in_the_file_does_not_hide_the_request(self):
        self.saved = server.shell_log._FOLDER_NOTE % '/srv/other' + self.saved
        self.assertEqual(self.clear(screen('request_60x45'), self.empty), [['C-e', 'C-u']])

    def test_keeps_every_text_that_is_not_exactly_its_own_request(self):
        own = screen('request_60x45')
        drafts = FIXTURES.with_name('antigravity_1.6.3_drafts')
        for name, shown in {
            'typed after': screen('typed_after_60x45'),
            'typed before': own.replace('[Tether review request]', 'x[Tether review request]'),
            'typed inside': own.replace('Read the ', 'Read  the', 1),
            'other folder': own.replace('/srv/b1688-examples/', '/srv/b1688-elsewher/'),
            'other label': own.replace('[Tether review request]', '[Tether review-request]'),
            'other text': screen('short_36x45', drafts),
            'capped': screen('capped_60x16', drafts),
            'folded': screen('long3000_36x40', drafts),
            'empty': self.empty,
        }.items():
            with self.subTest(name):
                self.assertTrue(name in ('typed after', 'other text', 'capped', 'folded') or shown != own)
                self.assertEqual(self.clear(shown), [])

    def test_keeps_the_request_when_the_file_does_not_prove_it(self):
        for name, saved in {
            'missing file': None,
            'other id': request('bbbbbbbb'),
            'other worker': request('01506bfc', '%8'),
            'not a request': 'Review id: 01506bfc.',
        }.items():
            with self.subTest(name):
                self.saved = saved
                self.assertEqual(self.clear(screen('request_60x45')), [])

    def test_only_a_review_request_to_antigravity_reads_the_box(self):
        for entry, text in ((self.entry, '[Tether review] Approved by the reviewer tab (%7):\n\nFine.'),
                            (dict(self.entry, agent='codex'), request('aaaaaaaa')),
                            (dict(self.entry, agent_channel='acp'), request('aaaaaaaa'))):
            with patch.object(review_links, 'clear_own_agy_draft') as clear:
                review_links.clear_unsent_request(entry, text)
            clear.assert_not_called()

    def test_sends_no_more_keys_when_text_stays_after_the_first_clear(self):
        with self.assertRaisesRegex(terminal.DraftError, 'could not clear its own unsent text'):
            self.clear(screen('request_60x45'), screen('typed_after_60x45'))
        self.assertEqual(self.keys, [['C-e', 'C-u']])

    def test_review_send_clears_before_the_new_prompt_file_and_the_paste(self):
        order = []
        with tempfile.TemporaryDirectory() as folder, patch.object(review_links.paths, 'CACHE', Path(folder)), \
                patch.object(server.shell_log, 'folder_note', return_value=''), \
                patch.object(review_links, 'clear_own_agy_draft', side_effect=lambda *_: order.append(
                    ('clear', list(Path(folder).rglob('prompt-files/*')))) or True), \
                patch.object(server, 'terminal_submit', side_effect=lambda *_, **__: order.append('submit')):
            server.review_send(dict(self.entry, thread='t', transcript='/srv/t', agent_version='1.6.4'),
                               request('aaaaaaaa'), 'Idle', receipt=True)
        self.assertEqual(order, [('clear', []), 'submit'])

    def test_a_request_still_reaches_an_acp_reviewer(self):
        import agy_acp
        entry = dict(self.entry, agent_channel='acp', thread='t', transcript='/srv/t', agent_version='1.6.4')
        with tempfile.TemporaryDirectory() as folder, patch.object(review_links.paths, 'CACHE', Path(folder)), \
                patch.object(server.shell_log, 'folder_note', return_value=''), \
                patch.object(agy_acp, 'send_prompt', return_value='submitted') as send:
            self.assertEqual(server.review_send(entry, request('aaaaaaaa'), 'Idle', receipt=True), 'submitted')
        self.assertIn('Review id: aaaaaaaa.', send.call_args.args[1])


class ClaudeStaleRequestTests(unittest.TestCase):
    """B1049: real Claude 2.1.358 screens. `killed`: a restart between the paste and Enter. `escaped`: Esc put it back."""
    folder = FIXTURES.with_name('claude_2.1.358_stale_request')

    def setUp(self):
        self.enterContext(patch.object(terminal, 'verify'))
        self.enterContext(patch.object(terminal.time, 'sleep'))
        self.enterContext(patch.dict(terminal._quiet_drafts, clear=True))
        self.saved = request('aaaa1111')
        self.enterContext(patch.object(review_links.injected_prompts, 'prompt_file_text', side_effect=lambda name: self.saved))
        self.entry = {'id': '%9', 'agent': 'claude', 'agent_version': '2.1.358', 'thread': 't', 'transcript': '/srv/t'}

    def offer(self, *screens, text=None, sent=None, kind='review', typed=False):
        """Offer the new request to a pane. Each send-keys moves it to the next of `screens`; the last one stays.
        sent: the delivery id of the receipt for the first screen's pointer, by default the one on that screen. Return
        the keys of each send-keys."""
        shown = terminal.ANSI_SGR.sub('', screens[0])
        folder = re.search(r'/srv/\S+\n  \S+(?=/prompt-files/)', shown)
        cache = Path(folder[0].replace('\n  ', '')) if folder else CACHE
        keys = []

        def run(argv, **_):
            if argv[1] == 'send-keys':
                keys.append(argv[4:])
            if argv[1] == 'list-clients':
                return Mock(stdout=f'{int(terminal.time.time()) + 1}\t0\t1\n' if typed else '')
            return Mock(stdout=screens[min(len(keys), len(screens) - 1)] if argv[1] == 'capture-pane' else '')

        injected = review_links.injected_prompts
        with tempfile.TemporaryDirectory() as receipts, patch.object(injected, 'ROOT', Path(receipts)), \
                patch.object(review_links.paths, 'CACHE', cache), \
                patch.object(review_links, 'clear_own_claude_draft',
                             side_effect=lambda entry, is_own: terminal.clear_own_claude_draft(entry, is_own, run)):
            name = re.search(r'[0-9a-f]{32}\.txt', re.sub(r'\s', '', shown))
            delivery_id = sent or (re.findall(r'\[Tether id ([0-9a-f]{16})\]', shown) or ['0' * 16])[-1]
            if name:
                pointer = injected._pointer_line(str(cache / 'prompt-files' / name[0]), review_links._request_label('aaaa1111'))
                with patch.object(injected.secrets, 'token_hex', return_value=delivery_id), \
                        injected.track_send(self.entry, pointer, kind):
                    pass
            self.keys = keys
            review_links.clear_unsent_request(self.entry, text or request('bbbb2222'))
        return keys

    @staticmethod
    def emptied(shown):
        head, box = shown[:shown.index('❯')], shown[shown.index('❯'):]
        return head + re.sub(r'(?s)❯.*?\n(?=\x1b\[38;5;244m─)', '❯\xa0\n', box, count=1)

    CLEARED = [['C-k'] * 8 + ['C-u'] * 8, ['C-s']]

    def test_removes_its_own_request_after_a_kill_or_esc(self):
        for name in ('killed_120x40', 'escaped_120x40'):
            with self.subTest(name):
                own = screen(name, self.folder)
                self.assertEqual(self.offer(own, self.emptied(own)), self.CLEARED)

    def test_keeps_the_request_without_a_matching_receipt(self):
        own = screen('killed_120x40', self.folder)
        self.assertEqual(self.offer(own, sent='c95751e2f7a0c31d'), [])
        self.assertEqual(self.offer(own, kind='agent'), [])

    def test_presses_nothing_more_when_someone_types_or_text_stays(self):
        own = screen('killed_120x40', self.folder)
        with self.assertRaisesRegex(terminal.DraftError, 'Someone is typing'):
            self.offer(own, typed=True)
        self.assertEqual(self.keys, [])
        with self.assertRaisesRegex(terminal.DraftError, 'could not clear its own unsent text'):
            self.offer(own, screen('own_text_120x40', self.folder))
        self.assertEqual(self.keys, self.CLEARED[:1])

    def test_keeps_every_text_that_is_not_exactly_its_own_request(self):
        own = screen('killed_120x40', self.folder)
        for name, shown in {
            'typed after': screen('typed_after_120x40', self.folder),
            'own text': screen('own_text_120x40', self.folder),
            'typed before': own.replace('[Tether review request]', 'x[Tether review request]'),
            'typed inside': own.replace('Read the ', 'Read  the', 1),
            'other folder': own.replace('/prompt-files/', '/prompt-filez/'),
            'delivery line removed': re.sub(r'\n\n  \[Tether id \w+\]', '', own),
            'delivery line edited': own.replace('[Tether id c9', '[Tether id  c9'),
        }.items():
            with self.subTest(name):
                self.assertNotEqual(shown, own)
                self.assertEqual(self.offer(shown), [])

    def test_keeps_the_request_when_the_file_does_not_prove_it(self):
        for name, saved in {'missing file': None, 'other id': request('cccc3333'), 'other worker': request('aaaa1111', '%8'),
                            'not a request': 'Review id: aaaa1111.'}.items():
            with self.subTest(name):
                self.saved = saved
                self.assertEqual(self.offer(screen('killed_120x40', self.folder)), [])

    def test_only_a_review_request_clears_the_box(self):
        self.assertEqual(self.offer(screen('killed_120x40', self.folder),
                                    text='[Tether review] Approved by the reviewer tab (%7):'), [])

    def test_a_short_folder_does_not_let_a_deleted_delivery_line_pass(self):
        # B1049 review round 1: the pointer alone draws the same rows in agy and Claude when no path is split.
        pointer = review_links.injected_prompts._pointer_line(
            f'/srv/user/.cache/mobile-tmux/prompt-files/{"c5d9" * 8}.txt', review_links._request_label('aaaa1111'))
        for width in (120, 160):
            # The composer is four cells narrower than the pane, and capture-pane drops spaces at the end of a row.
            rows = terminal._DraftRows([row.rstrip(' ') for row in terminal._claude_wrap_line(pointer, width - 4)],
                                       width=width - 4, claude_wrap=True, complete=True, height=40)
            with self.subTest(width=width), patch.object(review_links.paths, 'CACHE', Path('/srv/user/.cache/mobile-tmux')), \
                    patch.object(review_links, 'clear_own_claude_draft', side_effect=lambda _, is_own: is_own(rows)) as clear, \
                    patch('builtins.print') as cleared:
                review_links.clear_unsent_request(self.entry, request('bbbb2222'))
                clear.assert_called_once()
                cleared.assert_not_called()

    def test_a_pane_left_in_scrollback_does_not_block_the_request(self):
        # B1049 review round 2: an empty box in copy mode refused the request that submit would have sent.
        run = Mock(return_value=Mock(stdout=''))
        with patch.object(terminal, 'prompt_draft', return_value=[]):
            self.assertFalse(terminal.clear_own_claude_draft(self.entry, lambda *_: True, run))
        self.assertEqual([call.kwargs for call in terminal.verify.call_args_list], [{'leave_copy_mode': True}])

    def test_an_input_box_that_cannot_be_verified_is_left_alone(self):
        run = Mock(return_value=Mock(stdout=''))
        with patch.object(terminal, 'prompt_draft', side_effect=terminal.UnverifiedBox('no closing rule')):
            self.assertFalse(terminal.clear_own_claude_draft(self.entry, lambda *_: True, run))
        # review_links retries after a RuntimeError, as it does when the stash step cannot read the box.
        with patch.object(terminal, 'prompt_draft', side_effect=subprocess.TimeoutExpired('tmux', 5)), \
                self.assertRaises(RuntimeError):
            terminal.clear_own_claude_draft(self.entry, lambda *_: True, run)
        run.assert_not_called()


class StopWaitsForTheSendTests(unittest.TestCase):
    """server.finish_send runs in the SIGTERM handler, just before the process ends."""

    def setUp(self):
        self.lock = send_timing.SendLock()
        self.enterContext(patch.object(server, 'SEND_LOCK', self.lock))
        self.enterContext(patch.object(review_links, '_lock', threading.Lock()))
        self.reserved = {}
        self.enterContext(patch.object(review_links, '_feedback_in_flight', self.reserved))
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.carried = Path(self.folder.name) / 'entered-sends.json'
        self.enterContext(patch.object(server.paths, 'ENTERED_SENDS', self.carried))

    def test_a_stop_lets_the_send_finish_and_its_link_record_it(self):
        done, typing, recorded = [], threading.Event(), threading.Event()
        stopping = threading.Event()

        def send():
            with self.lock:
                self.reserved['link'] = object()
                typing.set()
                stopping.wait(5)
                done.append('Enter')
            recorded.wait(5)
            with review_links._lock:
                self.reserved.clear()
                done.append('recorded')

        def ask_for_lock(timeout, acquire=self.lock.acquire):
            stopping.set()
            taken = acquire(timeout=timeout)
            recorded.set()
            return taken

        thread = threading.Thread(target=send)
        thread.start()
        self.assertTrue(typing.wait(5))
        with patch.object(self.lock, 'acquire', side_effect=ask_for_lock):
            server.finish_send()
        thread.join(5)
        self.assertEqual(done, ['Enter', 'recorded'])
        # Nothing can type or write a link after this point.
        self.assertFalse(self.lock.acquire(blocking=False))
        self.assertFalse(review_links._lock.acquire(blocking=False))
        self.assertTrue(self.carried.exists())

    def test_the_next_server_takes_the_entered_sends_once(self):
        """B1743: with the list, a page proves that a send which the restart refused never reached Enter."""
        with patch.object(send_timing, '_entered', deque([('%1', 'a', 10.0)])), \
                patch.object(send_timing, '_entered_since', 5.0):
            server.finish_send()
        with patch.object(send_timing, '_entered', deque()), patch.object(send_timing, '_entered_since', 99.0):
            send_timing.load(self.carried)
            self.assertEqual(send_timing.report('%1'), {'entered': ['a'], 'enteredSince': 5000})
        with patch.object(send_timing, '_entered', deque()), patch.object(send_timing, '_entered_since', 99.0):
            send_timing.load(self.carried)  # a crash after the first load leaves no list
            self.assertEqual(send_timing.report('%1'), {'entered': [], 'enteredSince': 99000})

    def test_a_stop_does_not_wait_for_ever(self):
        self.reserved['link'] = object()
        with patch.object(server, 'SEND_FINISH', .01), self.lock:
            server.finish_send()
        review_links.finish_deliveries(.01)
        self.assertTrue(review_links._lock.locked())
        self.assertFalse(self.carried.exists())  # a send may still press Enter: the next server must not trust a list


if __name__ == '__main__':
    unittest.main()

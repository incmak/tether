"""Close snapshots use the backlog file, but never the user's backlog."""
import unittest_isolated  # noqa: F401
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import io
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import backlog
import backlog_release
import paths


class BacklogReleaseTests(unittest.TestCase):
    pane = '%12'
    chat = 'ea08ee01-0000-0000-0000-000000000001'
    who = f'claude · tmux $3 · pane {pane} · chat {chat}'
    doing = f'  - Doing: {who}'
    other = 'codex · tmux $8 · pane %97 · chat 12345678-other'

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'TETHER', root))
        self.file = backlog.folder() / 'BACKLOG.md'
        self.file.parent.mkdir()

    def claim(self, ref):
        return {'id': ref, 'doing': self.doing}

    def capture(self):
        return backlog_release.capture(self.pane, self.chat)

    def write_items(self, *refs):
        self.file.write_text(''.join(f'- [ ] Item #{ref}\n{self.doing}\n' for ref in refs))

    def test_capture_matches_the_pane_and_chat_or_the_pane_of_a_line_without_a_chat(self):
        old = self.doing.replace('pane %12 ', 'pane %123 ')
        other_chat = self.doing.replace(self.chat, self.chat + '0')
        self.file.write_text(
            f'- [ ] Match #B1\n  - Detail\n\n{self.doing}\n'
            f'- [ ] No id\n{self.doing}\n'
            f'- [x] Finished #B2\n{self.doing}\n'
            f'- [ ] No pane #B3\n  - Doing: claude · chat {self.chat}\n'
            f'- [ ] No chat #B4\n  - Doing: claude · pane {self.pane}\n'
            '- [ ] Plain name #B5\n  - Doing: Mak\n'
            f'- [ ] Auto-resumed in this pane from another pane #B6\n{old}\n'
            f'- [ ] Pane now holds another chat #B7\n{other_chat}\n'
            f'- [ ] Last status wins #B8\n{self.doing}\n  - Doing: {self.other}\n'
            f'- [ ] A mention in a detail is insufficient #B9\n  - Note: {self.who}\n'
            f'- [ ] Ambiguous pane #B10\n{self.doing} · pane %20\n'
            f'- [ ] Ambiguous chat #B11\n{self.doing} · chat another-chat\n'
            f'- [ ] A short CLI chat ID with an underscore #B12\n  - Doing: claude · pane {self.pane} · chat a_b\n')
        # B1453: an Antigravity tab writes no chat; its line is owned by the pane alone, as in backlog._names.
        chatless = {'id': 'B4', 'doing': f'  - Doing: claude · pane {self.pane}'}
        self.assertEqual(self.capture(), [self.claim('B1'), chatless])
        self.assertEqual(backlog_release.capture(self.pane, None), [chatless])
        self.assertEqual(backlog_release.capture(None, self.chat), [])

    def test_gone_needs_proof_that_the_tab_is_gone(self):
        """B1457: the pane is gone and its chat is nowhere, or the pane proves another chat. Anything unclear is alive."""
        panes = {'%1': None, '%2': 'chat-new', '%3': 'chat-moved'}
        chats, waiting = {'chat-new', 'chat-moved'}, {'chat-asleep'}

        def gone(owner):
            return backlog_release.gone(f'  - Doing: {owner}', panes, chats, waiting)
        self.assertTrue(gone('claude · tmux $1 · pane %9 · chat chat-old'))
        self.assertTrue(gone('claude · pane %9'))
        self.assertTrue(gone('claude · pane %2 · chat chat-old'))  # the pane now proves another chat
        for alive in ('claude · pane %1 · chat chat-old',  # the pane cannot prove its chat
                      'claude · pane %1', 'claude · pane %2',
                      'claude · pane %9 · chat chat-moved',  # the chat lives on in another pane
                      'claude · pane %9 · chat chat-asleep',  # auto-resume may bring it back
                      'claude · pane %9 · handoff to a new tab',
                      'codex', 'Mak', 'claude · pane %9 · pane %8', 'claude · pane %9 · chat aaaa · chat bbbb'):
            self.assertFalse(gone(alive), alive)
        self.assertFalse(backlog_release.gone('  - Note: claude · pane %9', panes, chats, waiting))
        self.assertTrue(gone('claude · pane %2 · chat a_b'))  # a CLI chat ID with an underscore

    def test_release_preserves_new_claims_and_items_added_to_the_capture_set_later(self):
        self.file.write_text(f'- [ ] Taken over #B1\n{self.doing}\n'
                             f'- [ ] Unchanged #B2\n{self.doing}\n'
                             '- [ ] Claimed later #B3\n')
        claims = self.capture()
        backlog.start('B1', self.other)
        backlog.start('B3', self.who)
        self.assertEqual(backlog_release.release(claims), ['B2'])
        self.assertEqual(self.capture(), [self.claim('B3')])
        self.assertIn(f'  - Doing: {self.other}', backlog.show('B1'))
        with patch.object(backlog, '_replace') as replace:
            self.assertEqual(backlog_release.release(claims), [])
            replace.assert_not_called()

    def test_capture_skips_a_handoff_reservation(self):
        # B683: a reservation for a new tab names the handing tab, but it must stay when that tab closes.
        self.file.write_text(f'- [ ] Handed #B1\n{self.doing} · handoff to a new tab · note see B1\n'
                             f'- [ ] Own #B2\n{self.doing}\n')
        self.assertEqual(self.capture(), [self.claim('B2')])

    def test_release_removes_only_the_last_doing_line(self):
        self.file.write_text(f'- [ ] Item #B1\n  - Doing: Mak\n\n{self.doing}\n  - Detail\n')
        self.assertEqual(backlog_release.release(self.capture()), ['B1'])
        self.assertEqual(self.file.read_text(), '- [ ] Item #B1\n  - Doing: Mak\n\n  - Detail\n')

    def test_restore_rebinds_released_and_unchanged_claims_across_projects(self):
        detail = '  - The issue includes %12, $3, and B1'
        self.file.write_text(f'## App\n- [ ] First #B1\n{self.doing}\n{detail}\n\n'
                             f'## Docs\n- [ ] Second #B40\n{self.doing}\n')
        claims = self.capture()
        self.assertEqual(claims, [self.claim('B1'), self.claim('B40')])
        self.assertEqual(backlog_release.release(claims[:1]), ['B1'])
        self.assertEqual(backlog_release.restore(claims, '%12', '%20', '$5'), ['B1', 'B40'])
        rebound = self.doing.replace('pane %12', 'pane %20').replace('tmux $3', 'tmux $5')
        self.assertEqual(self.file.read_text(), f'## App\n- [ ] First #B1\n{rebound}\n{detail}\n\n'
                                                f'## Docs\n- [ ] Second #B40\n{rebound}\n')
        self.assertEqual(self.capture(), [])

    def test_restore_changes_only_the_pane_and_session_tokens(self):
        doing = f'{self.doing} · reference %12 and $3'
        self.file.write_text(f'- [ ] First #B1\n{doing}\n'
                             f'- [ ] Missing session #B2\n{self.doing.replace("tmux $3 · ", "")}\n')
        self.assertEqual(backlog_release.restore(self.capture(), '%12', '%20', '$5'), ['B1', 'B2'])
        text = self.file.read_text()
        self.assertIn(f'  - Doing: claude · tmux $5 · pane %20 · chat {self.chat} · reference %12 and $3', text)
        self.assertIn(f'  - Doing: claude · pane %20 · chat {self.chat}', text)

    def test_restore_skips_taken_done_and_missing_items(self):
        self.write_items('B1', 'B2', 'B3')
        claims = self.capture()
        backlog_release.release(claims)
        backlog.start('B1', self.other)
        backlog.mark_done('B2')
        state = backlog.read()
        backlog.save(state['text'].replace('- [ ] Item #B3\n', ''), state['version'])
        with patch.object(backlog, '_replace') as replace:
            self.assertEqual(backlog_release.restore(claims, '%12', '%20', '$5'), [])
            replace.assert_not_called()

    def test_busy_lock_has_a_bounded_wait_and_does_not_write(self):
        self.write_items('B1')
        claims = self.capture()
        held, stop = threading.Event(), threading.Event()

        def hold():
            with backlog._locked():
                held.set()
                self.assertTrue(stop.wait(5))

        elapsed = 0.0

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=advance)
        with ThreadPoolExecutor(max_workers=1) as worker:
            holder = worker.submit(hold)
            try:
                self.assertTrue(held.wait(5))
                with patch.object(backlog_release, 'time', clock), redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(self.capture(), claims)  # a read needs no lock
                    self.assertEqual(elapsed, 0)
                    self.assertEqual(backlog_release.release(claims), [])
                    self.assertEqual(elapsed, 2)
                    with backlog_release.budget():
                        self.assertEqual(backlog_release.restore(claims, '%12', '%20', '$5'), [])
                        self.assertEqual(elapsed, 4)
                        with patch.object(backlog, '_try_locked', wraps=backlog._try_locked) as try_lock:
                            self.assertEqual(backlog_release.release(claims), [])
                            try_lock.assert_called_once()
                        self.assertEqual(elapsed, 4)
                self.assertEqual(len(errors.getvalue().splitlines()), 3)
                self.assertIn('the backlog lock is busy', errors.getvalue())
            finally:
                stop.set()
            holder.result(timeout=5)
        self.assertEqual(self.capture(), claims)

    def test_missing_backlog_does_not_get_created(self):
        self.assertEqual(self.capture(), [])
        self.assertEqual(backlog_release.release([self.claim('B1')]), [])
        self.assertEqual(backlog_release.restore([self.claim('B1')], '%12', '%20', '$5'), [])
        self.assertFalse(self.file.exists())

    def test_bad_backlog_does_not_escape_any_operation(self):
        claims = [self.claim('B1')]
        target = self.file.with_name('target.md')
        target.write_text('Keep this text.\n')
        for kind in ('unreadable', 'too large', 'link'):
            with self.subTest(kind=kind):
                if kind == 'unreadable':
                    self.file.mkdir()  # opening a directory for text fails even as root
                elif kind == 'too large':
                    self.file.write_text('x' * (backlog.LIMIT + 1))
                else:
                    self.file.symlink_to(target)
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(self.capture(), [])
                    self.assertEqual(backlog_release.release(claims), [])
                    self.assertEqual(backlog_release.restore(claims, '%12', '%20', '$5'), [])
                self.assertEqual(len(errors.getvalue().splitlines()), 3)
                if kind == 'unreadable':
                    self.file.rmdir()
                else:
                    self.file.unlink()
        self.assertEqual(target.read_text(), 'Keep this text.\n')

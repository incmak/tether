"""Exercise watch storage, process groups, routing, and delivery without an agent pane."""
import unittest_isolated  # noqa: F401
from contextlib import contextmanager, nullcontext, redirect_stdout, redirect_stderr
from functools import partial
import io
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

import agent_watch_cli as cli
import audit
import auth
import caller_pane
import injected_prompts
import notification_priority
import paths
import review_links
import server
import terminal_input
import watches
from test_tmux_isolation import private_tmux


class FakeChild:
    def __init__(self):
        self.lines = []
        self.dead = False

    def drain(self, directory):
        lines, self.lines = self.lines, []
        return lines

    def exited(self):
        return self.dead

    def close(self):
        return 1

    def error(self, code):
        return 'test error'


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = watches.Store(self.root / 'watches')
        self.now = 1000
        self.tmux = '23:42'
        self.entry = dict(id='%12', agent='claude', thread='first', writable=True, transcript='known.jsonl')
        self.entries = [self.entry]
        self.state = 'Idle'
        self.fresh = Mock(side_effect=lambda: self.entries)
        self.fresh_status = Mock(side_effect=lambda _: {'state': self.state})
        self.submit = Mock()
        self.track = Mock(side_effect=self.tracked)
        self.launch = Mock(side_effect=lambda *_: FakeChild())
        self.runner = self.new_runner()

    @contextmanager
    def tracked(self, entry, text, label, kind):
        yield text

    def new_runner(self, launch=None):
        runner = watches.Runner(self.store, entries=lambda: self.entries, fresh=self.fresh,
                                tmux_id=lambda: self.tmux, status=lambda _: {'state': self.state},
                                fresh_status=self.fresh_status,
                                lock=threading.Lock(), submit_locked=self.submit, track=self.track,
                                send_gap=6, clock=lambda: self.now, launch=launch or self.launch)
        self.addCleanup(runner.stop)
        return runner

    def add(self, *, cmd='echo event', gap=60, name='CI'):
        return self.store.add(dict(name=name, cmd=cmd, min_gap=gap),
                              watches._owner(self.entry, self.tmux), str(self.root), self.now)['id']

    def tick(self, after=0):
        self.now += after
        self.runner.tick()

    def run_watch(self, **kwargs):
        watch_id = self.add(**kwargs)
        self.assertTrue(self.runner.claim())
        self.tick()
        return watch_id, self.runner.child[watch_id][0]

    def read(self, watch_id):
        return next(watch for watch in self.store.list() if watch['id'] == watch_id)

    def test_five_lines_coalesce_then_stay_delivered(self):
        watch_id, child = self.run_watch()
        self.submit.assert_not_called()
        child.lines = [f'event {i}' for i in range(1, 6)]
        self.tick(2)
        info = self.read(watch_id)
        self.assertEqual(info['delivered'], 5)
        self.assertEqual(Path(info['spool']).read_text().splitlines(), [f'event {i}' for i in range(1, 6)])
        self.assertEqual(self.submit.call_args.args[0],
                         f'[Tether watch W1 "CI"] 5 new event(s). Read them: {info["spool"]} '
                         '(lines 1-5). Handle them, then end your turn.')
        self.assertEqual(self.submit.call_args.kwargs, {'exact': True, 'idle_only': True})
        self.assertEqual(self.track.call_args.args[-1], 'watch')
        self.tick(60)
        self.submit.assert_called_once()
        for path in (self.store.root, self.store.directory(watch_id), self.store.directory(watch_id) / 'state'):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        for path in (Path(info['spool']), self.store.root / 'watches.json'):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for name in ('.lock', '.runner'):
            self.assertEqual((self.store.root / name).stat().st_mode & 0o777, 0o200)

    def test_gap_waits_and_coalesces_until_the_next_send(self):
        watch_id, child = self.run_watch(gap=10)
        child.lines = ['first']
        self.tick()
        child.lines = ['next', 'last']
        self.tick(9)
        self.assertEqual(self.read(watch_id)['delivered'], 1)
        self.tick(1)
        self.assertEqual(self.read(watch_id)['delivered'], 3)
        self.assertIn('(lines 2-3)', self.submit.call_args.args[0])

    def test_a_wake_that_cannot_go_never_takes_the_send_lock(self):
        watch_id, child = self.run_watch()
        lock = self.runner.lock = Mock(wraps=threading.Lock())
        self.runner.draft = Mock(return_value='half a message')
        child.lines = ['done']
        self.tick()
        lock.acquire.assert_not_called()
        self.submit.assert_not_called()
        with self.store.locked() as data:
            info = data['watches'][watch_id]
        self.assertEqual((info['delivered'], info['send_failures'], info['retry_at']), (0, 1, self.now + 10))
        self.runner.draft.return_value = ''
        self.fresh_status.side_effect = lambda _: {'state': 'Working'}
        self.tick(10)
        lock.acquire.assert_not_called()
        self.fresh_status.side_effect = lambda _: {'state': 'Idle'}
        self.tick()
        lock.acquire.assert_called_once()
        self.submit.assert_called_once()
        self.assertEqual(self.read(watch_id)['delivered'], 1)

    def test_a_wake_reads_only_its_tab_under_the_send_lock(self):
        # B1796: a scan of every tab can take seconds, and every chat send waits for that lock.
        watch_id, child = self.run_watch()

        def scan():
            self.assertFalse(self.runner.lock.locked())
            return self.entries

        def reread(entries, panes):
            self.assertTrue(self.runner.lock.locked())
            self.assertEqual((entries, panes), ([self.entry], [self.entry['id']]))
            return found
        self.fresh.side_effect = scan
        self.runner.reread = Mock(side_effect=reread)
        child.lines = ['done']
        found = []  # the tab ended while this wake waited for the lock
        self.tick()
        self.runner.reread.assert_called_once()
        self.submit.assert_not_called()
        found = [self.entry]
        self.tick(60)
        self.submit.assert_called_once()
        self.assertEqual(self.read(watch_id)['delivered'], 1)

    def test_a_draft_typed_before_the_lock_stops_the_wake(self):
        watch_id, child = self.run_watch()
        self.runner.draft = Mock(side_effect=['', 'typed just now'])
        child.lines = ['done']
        self.tick()
        self.assertEqual(self.runner.draft.call_count, 2)
        self.submit.assert_not_called()
        self.assertEqual(self.read(watch_id)['delivered'], 0)
        self.assertFalse(self.runner.lock.locked())

    def test_only_a_draft_of_the_current_chat_holds_back_the_wake(self):
        thread, old = '11111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222'
        self.enterContext(patch.object(server.prefs_sync, 'FILE', self.root / 'prefs.json'))
        self.entry.update(thread=thread, owner_pid=24, process_start='800')
        pane, agent = self.entry['id'], self.entry['agent']
        self.runner.draft = server._chat_draft
        watch_id, child = self.run_watch(gap=10)

        def save(**texts):
            server.prefs_sync.save({'drafts': {key: {'text': text, 'at': self.now} for key, text in texts.items()}})

        current = [json.dumps(key) for key in ([pane, thread], [pane, None, agent], [pane, 'pending-24-800'])]
        past = {json.dumps([pane, old]): 'old chat', pane: 'before chat keys', json.dumps(['%99', thread]): 'other tab'}
        save(**past)
        for sent, key in enumerate(current, 1):
            with self.subTest(key=key):
                child.lines = ['event']
                save(**{key: 'half a message'})
                with self.assertLogs('watches', 'WARNING') as logged:
                    self.tick(60)
                self.assertIn('The tab has a draft.', logged.output[0])
                self.assertEqual(self.submit.call_count, sent - 1)
                self.now += 60
                save(**{key: ''})
                self.tick()
                self.assertEqual((self.submit.call_count, self.read(watch_id)['delivered']), (sent, sent))
        drafts = server.prefs_sync.load()['prefs']['drafts']
        self.assertEqual({key: drafts[key]['text'] for key in past}, past)

    def test_a_stranded_draft_from_before_the_thread_stops_holding_back_the_wake(self):
        thread, other = '11111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222'
        self.enterContext(patch.object(server.prefs_sync, 'FILE', self.root / 'prefs.json'))
        self.enterContext(patch.object(server.time, 'monotonic', side_effect=lambda: self.now))
        self.enterContext(patch.dict(server.EARLY_DRAFTS, clear=True))
        self.entry.update(owner_pid=24, process_start='800')
        pane, agent = self.entry['id'], self.entry['agent']

        def save(key, text):
            self.now += 0.001  # the store keeps the newest edit
            server.prefs_sync.save({'drafts': {json.dumps(key): {'text': text, 'at': self.now}}})

        for early in ([pane, None, agent], [pane, 'pending-24-800']):
            with self.subTest(key=early):
                self.entry['thread'] = thread
                save(early, 'typed before the first thread')
                self.assertTrue(server._chat_draft(self.entry))
                self.now += server.EARLY_DRAFT_HOLD - 1
                self.assertTrue(server._chat_draft(self.entry), 'an open page can still move it')
                self.now += 1
                self.assertEqual(server._chat_draft(self.entry), '')
                save(early, 'typed before the first thread, and still being typed')
                self.assertTrue(server._chat_draft(self.entry), 'an edit starts the hold again')
                self.now += server.EARLY_DRAFT_HOLD
                self.assertEqual(server._chat_draft(self.entry), '')
                self.entry['thread'] = other
                self.assertTrue(server._chat_draft(self.entry), 'a new thread starts the hold again')
                self.now += server.EARLY_DRAFT_HOLD
                save([pane, other], 'in the box')
                self.assertEqual(server._chat_draft(self.entry), 'in the box')
                save([pane, other], '')
                self.assertEqual(server._chat_draft(self.entry), '')
                self.entry['thread'] = None
                self.assertTrue(server._chat_draft(self.entry), 'without a thread the box shows it')
                self.now += server.EARLY_DRAFT_HOLD
                self.assertTrue(server._chat_draft(self.entry), 'without a thread the box shows it')
                self.assertTrue(server._web_draft(pane), 'closing and sleeping still see it')
                save(early, '')
                self.assertEqual(server._chat_draft(self.entry), '')
                self.entry['thread'] = other
                self.assertEqual(server._chat_draft(self.entry), '')
                self.assertEqual(server.EARLY_DRAFTS, {})

    def test_a_wake_goes_out_past_a_stranded_draft_and_keeps_it(self):
        self.enterContext(patch.object(server.prefs_sync, 'FILE', self.root / 'prefs.json'))
        self.enterContext(patch.object(server.time, 'monotonic', side_effect=lambda: self.now))
        self.enterContext(patch.dict(server.EARLY_DRAFTS, clear=True))
        self.entry.update(thread='11111111-1111-4111-8111-111111111111', owner_pid=24, process_start='800')
        key = json.dumps([self.entry['id'], 'pending-24-800'])
        server.prefs_sync.save({'drafts': {key: {'text': 'stranded', 'at': self.now}}})
        self.runner.draft = server._chat_draft
        watch_id, child = self.run_watch()
        child.lines = ['event']
        with self.assertLogs('watches', 'WARNING'):
            self.tick()
        self.submit.assert_not_called()
        with self.assertLogs('watches', 'WARNING'):
            self.tick(10)
        self.submit.assert_not_called()
        self.tick(server.EARLY_DRAFT_HOLD)
        self.submit.assert_called_once()
        self.assertEqual(self.read(watch_id)['delivered'], 1)
        self.assertEqual(server.prefs_sync.load()['prefs']['drafts'][key]['text'], 'stranded')

    def test_a_draft_that_the_page_moves_between_the_reads_still_counts(self):
        thread = '11111111-1111-4111-8111-111111111111'
        entry = dict(self.entry, thread=thread, owner_pid=24, process_start='800')
        pane = entry['id']
        store = {json.dumps([pane, 'pending-24-800']): {'text': 'moving', 'at': 1}}

        def load(**_):
            before = dict(store)
            store.clear()
            store[json.dumps([pane, thread])] = {'text': 'moving', 'at': 2}
            return {'prefs': {'drafts': before}}

        with patch.object(server.prefs_sync, 'load', side_effect=load), patch.dict(server.EARLY_DRAFTS, clear=True):
            self.assertEqual(server._chat_draft(entry), 'moving')

    def test_busy_approval_and_draft_do_not_consume_events(self):
        watch_id, child = self.run_watch()
        child.lines = ['pending']
        for self.state in ('Working', 'Approval', 'Input needed'):
            self.tick(2)
            self.submit.assert_not_called()
            self.assertEqual(self.read(watch_id)['delivered'], 0)
        self.state = 'Idle'
        for error, retry in ((terminal_input.DraftError('draft'), 10), (terminal_input.DraftUnverified(), 30),
                             (injected_prompts.ReceiptNotSaved(), 60), (terminal_input.DeliveryUncertain(), 60)):
            self.submit.side_effect = error
            with self.assertLogs('watches', 'WARNING') as logged:
                self.tick()
            self.assertIn(f'Watch {watch_id} alert not sent to %12', logged.output[0])
            self.assertIn(f'next try in {retry}s): {type(error).__name__}: {error}', logged.output[0])
            count = self.submit.call_count
            self.assertEqual(self.read(watch_id)['delivered'], 0)
            self.tick(retry - 1)
            self.assertEqual(self.submit.call_count, count)
            self.now += 1
        self.submit.side_effect = None
        with self.assertLogs('watches', 'WARNING') as logged:
            self.tick()
        self.assertIn('stays unconfirmed', logged.output[0])
        self.assertEqual(self.submit.call_count, count)  # it may have arrived, and this send has no receipt to check
        child.lines = ['next']
        self.tick()
        self.assertEqual(self.read(watch_id)['delivered'], 2)

    def test_cached_status_skips_discovery_but_cannot_authorize_send(self):
        watch_id, child = self.run_watch()
        child.lines = ['pending']
        self.state = 'Working'
        self.tick()
        self.fresh.assert_not_called()
        self.fresh_status.assert_not_called()
        self.state = 'Idle'
        self.fresh_status.return_value = {'state': 'Working'}
        self.fresh_status.side_effect = None
        self.tick()
        self.fresh.assert_called_once()
        self.fresh_status.assert_called_once_with(self.entry)
        self.submit.assert_not_called()
        self.assertEqual(self.read(watch_id)['delivered'], 0)

    def test_confirmed_queue_advances_cursor_without_duplicate(self):
        self.submit.return_value = 'queued'
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                self.entry['agent'] = agent
                self.submit.reset_mock()
                watch_id, child = self.run_watch()
                child.lines = ['pending']
                self.tick(60)
                self.assertEqual(self.read(watch_id)['delivered'], 1)
                self.tick(60)
                self.submit.assert_called_once()

    def test_pane_gap_survives_removal_and_prevents_same_tick_wakes(self):
        first, child = self.run_watch()
        second = self.add()
        self.tick()
        child.lines = ['first']
        self.runner.child[second][0].lines = ['second']
        self.tick()
        self.submit.assert_called_once()
        self.store.act({'id': first}, 'remove', None)
        self.tick(5)
        self.submit.assert_called_once()
        self.tick(1)
        self.assertEqual(self.submit.call_count, 2)

    def test_missing_owner_parks_and_spools_then_uses_current_conversation(self):
        watch_id, child = self.run_watch()
        self.entries = []
        self.tick()
        self.tick(29)
        self.assertEqual(self.read(watch_id)['state'], 'running')
        child.lines = ['while away']
        self.tick(2)
        self.assertEqual((self.read(watch_id)['state'], self.read(watch_id)['written']), ('parked', 1))
        self.submit.assert_not_called()
        self.entries = [dict(self.entry, thread='after clear', transcript='new.jsonl')]
        self.tick()
        self.submit.assert_called_once()
        self.assertEqual(self.submit.call_args.args[1]['thread'], 'after clear')
        self.assertEqual(self.read(watch_id)['thread'], 'first')
        self.assertEqual(self.read(watch_id)['state'], 'running')

    def test_reused_pane_cannot_get_events_and_adopt_moves_it(self):
        watch_id, child = self.run_watch()
        self.tmux = '24:99'
        child.lines = ['one']
        self.tick()
        self.tick(31)
        self.submit.assert_not_called()
        self.assertEqual(self.read(watch_id)['state'], 'parked')
        new = dict(self.entry, id='%14', thread='new', agent='codex')
        self.entries.append(new)
        self.store.act({'id': watch_id}, 'adopt', watches._owner(new, self.tmux))
        self.tick()
        self.assertEqual(self.submit.call_args.args[1]['id'], '%14')
        self.assertEqual(self.read(watch_id)['agent'], 'claude')
        self.assertEqual(self.read(watch_id)['thread'], 'first')

    def test_second_runner_never_starts_a_script(self):
        _, _ = self.run_watch()
        second = self.new_runner(launch=Mock(side_effect=AssertionError('second runner launched')))
        self.assertFalse(second.claim())
        second.tick()
        second.launch.assert_not_called()
        self.runner.stop()
        self.assertTrue(second.claim())

    def test_five_eventless_exits_queue_one_failed_wake(self):
        watch_id, child = self.run_watch(gap=10)
        self.state = 'Working'
        for expected, delay in enumerate((*watches.RUN_BACKOFF, None), 1):
            child.dead = True
            self.tick()
            self.assertEqual(self.read(watch_id)['restarts'], expected)
            if delay:
                self.tick(delay - 1)
                self.assertEqual(self.launch.call_count, expected)
                self.tick(1)
                child = self.runner.child[watch_id][0]
        self.submit.assert_not_called()
        self.assertEqual(self.read(watch_id)['state'], 'failed')
        self.assertTrue(self.read(watch_id)['enabled'])
        self.state = 'Idle'
        self.tick()
        self.assertIn('stopped after 5 crashes. Last error: test error. Fix it, then run:',
                      self.submit.call_args.args[0])
        self.assertTrue(self.submit.call_args.args[0].endswith('agent_watch_cli.py start W1'))
        self.tick(watches.HOUR)
        self.submit.assert_called_once()
        self.assertEqual(self.launch.call_count, 5)
        self.store.act({'id': watch_id}, 'on', None)
        self.tick()
        self.assertEqual(self.launch.call_count, 6)
        self.assertEqual(self.read(watch_id)['state'], 'running')

    def test_events_break_crash_streak_and_an_hour_of_running_resets_counts(self):
        watch_id, child = self.run_watch()
        for attempt in range(6):
            child.dead = True
            if attempt % 2:
                child.lines = ['new source event']
            self.tick()
            self.tick(600)
            child = self.runner.child[watch_id][0]
        self.assertEqual(self.read(watch_id)['restarts'], 6)
        self.tick(watches.HOUR)
        self.assertEqual(self.read(watch_id)['restarts'], 0)

    def test_rotation_continues_numbering_and_logs_read_both_files(self):
        watch_id, child = self.run_watch(gap=10)
        child.lines = ['one']
        self.tick()
        self.state = 'Approval'
        with patch.object(watches, 'SPOOL_LIMIT', 5):
            child.lines = ['two']
            self.tick()
        child.lines = ['three']
        self.state = 'Idle'
        self.tick(10)
        info = self.read(watch_id)
        self.assertEqual((info['offset'], info['written'], info['delivered']), (2, 3, 3))
        directory = Path(info['spool']).parent
        self.assertIn(f'{directory / "events.1.log"} (lines 2-2), '
                      f'{directory / "events.log"} (lines 1-1)', self.submit.call_args.args[0])
        owner = watches._owner(self.entry, self.tmux)
        logs = self.store.act({'id': watch_id, 'n': 2}, 'logs', owner)
        self.assertEqual((logs['first_line'], logs['events']), (2, ['two', 'three']))

    def test_spool_recovers_fsynced_lines_and_an_interrupted_rotation(self):
        watch_id = self.add()
        directory = self.store.directory(watch_id)
        (directory / 'events.log').write_bytes(b'one\ntwo\npartial')
        self.assertTrue(self.runner.claim())
        self.tick()
        self.assertIn('(lines 1-2)', self.submit.call_args.args[0])
        self.assertEqual((directory / 'events.log').read_bytes(), b'one\ntwo\n')
        with self.store.locked() as data:
            data['watches'][watch_id]['rotating'] = True
            self.store.save(data)
        os.replace(directory / 'events.log', directory / 'events.1.log')
        with patch.object(watches, 'SPOOL_LIMIT', 5):
            self.tick(60)
        self.submit.assert_called_once()
        self.assertEqual(self.read(watch_id)['offset'], 2)
        self.assertEqual((directory / 'events.1.log').read_bytes(), b'one\ntwo\n')

    def test_real_bash_reaps_old_process_group_and_restart_has_no_wake(self):
        script = self.root / 'watch.sh'
        script.write_text('''
[[ -d "$TETHER_WATCH_STATE" && "$TETHER_WATCH_ID" == W1 ]] || exit 2
if [[ ! -f "$TETHER_WATCH_STATE/cursor" ]]; then
    touch "$TETHER_WATCH_STATE/cursor"
    printf 'one\\000\\033\\tend\\n\\033\\n'
    printf '%010000d\\n' 1
    printf 'diagnostic\\n' >&2
fi
sleep 60 &
echo "$!" > "$TETHER_WATCH_STATE/descendant"
wait
''')
        watch_id = self.add(cmd=f'exec /bin/bash {script}')
        directory = self.store.directory(watch_id)
        first = watches._launch(dict(id=watch_id, cwd=str(self.root), cmd=f'exec /bin/bash {script}'), directory)
        self.addCleanup(first.close)
        self.addCleanup(watches._reap, directory)
        lines = []
        deadline = watches.time.monotonic() + 5
        while len(lines) < 2:
            left = deadline - watches.time.monotonic()
            self.assertGreater(left, 0)
            readable, _, _ = select.select([first.stdout, first.stderr], [], [], left)
            self.assertTrue(readable, 'Watch script did not emit its test events.')
            lines.extend(first.drain(directory))
        self.assertEqual(lines, ['one\tend', '0' * 499 + '…'])
        mode = directory / 'state' / 'descendant'
        stopped = threading.Event()
        while not mode.exists() or not mode.read_text().strip():
            self.assertLess(watches.time.monotonic(), deadline)
            stopped.wait(.01)  # Wait for the script to publish its PID.
        descendant = int(mode.read_text())
        self.assertEqual(watches._proc(descendant)[0], first.process.pid)
        log = directory / 'stderr.log'
        while not log.exists() or not log.read_text():  # stderr can arrive after the stdout lines
            left = deadline - watches.time.monotonic()
            self.assertGreater(left, 0)
            select.select([first.stderr], [], [], left)
            lines.extend(first.drain(directory))
        self.assertEqual(log.read_text(), 'diagnostic\n')
        with self.store.locked() as data:
            data['watches'][watch_id]['delivered'] = 2
            watches._append(directory, data['watches'][watch_id], lines, self.now, lambda: self.store.save(data))
        self.runner = self.new_runner(watches._launch)
        self.assertTrue(self.runner.claim())
        first.process.wait(timeout=5)
        remaining = watches._proc(descendant)
        self.assertTrue(remaining is None or remaining[2] == 'Z')
        self.tick()
        second = self.runner.child[watch_id][0]
        self.assertNotEqual(second.process.pid, first.process.pid)
        while not mode.read_text().strip() or int(mode.read_text()) == descendant:
            self.assertLess(watches.time.monotonic(), deadline)
            stopped.wait(.01)
        self.tick(60)
        self.submit.assert_not_called()
        self.assertEqual(self.read(watch_id)['written'], 2)
        self.runner.stop()
        self.assertIsNotNone(second.process.returncode)
        self.assertFalse((directory / 'proc.json').exists())

    def test_off_and_remove_kill_real_scripts_and_remove_their_data(self):
        self.runner = self.new_runner(watches._launch)
        watch_id, child = self.run_watch(cmd='exec sleep 60')
        self.store.act({'id': watch_id}, 'off', None)
        self.store.act({'id': watch_id}, 'on', None)  # Before the runner sees the off state.
        self.tick()
        self.assertIsNotNone(child.process.returncode)
        replacement = self.runner.child[watch_id][0]
        self.store.act({'id': watch_id}, 'remove', None)
        self.tick()
        self.assertIsNotNone(replacement.process.returncode)
        self.assertFalse(self.store.directory(watch_id).exists())
        self.assertEqual(self.store.list(), [])

    def test_stderr_rotates_without_exceeding_the_file_limit(self):
        watch_id = self.add()
        directory = self.store.directory(watch_id)
        with patch.object(watches, 'STDERR_LIMIT', 5):
            watches._stderr(directory, b'one.\ntwo.\n!')
        self.assertEqual((directory / 'stderr.1.log').read_bytes(), b'two.\n')
        self.assertEqual((directory / 'stderr.log').read_bytes(), b'!')
        self.assertEqual((directory / 'stderr.log').stat().st_mode & 0o777, 0o600)

    def test_clean_shutdown_flushes_stdout_already_in_the_pipe(self):
        self.runner = self.new_runner(watches._launch)
        watch_id, child = self.run_watch(cmd='printf "final event\\n"; exec sleep 60')
        self.assertTrue(select.select([child.stdout], [], [], 5)[0])
        self.runner.stop()
        self.assertEqual(self.read(watch_id)['written'], 1)
        self.assertEqual(Path(self.read(watch_id)['spool']).read_bytes(), b'final event\n')
        self.submit.assert_not_called()

    def test_stale_proc_record_never_signals_a_reused_pid(self):
        with patch.object(watches, '_proc', return_value=(50, 'new start', 'S')), \
                patch.object(watches, '_signal_group') as kill:
            watches._terminate([{'pid': 50, 'pgid': 50, 'start': 'old start'}])
        kill.assert_not_called()


class HttpAndCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CACHE', self.root))
        self.enterContext(patch.object(audit, '_folder', return_value=self.root / 'audit'))
        self.enterContext(patch.object(auth, 'session_value', return_value='credential'))
        self.enterContext(patch.object(auth, 'MODE', 'token'))
        self.enterContext(patch.object(auth, 'tailscale_signed_in', return_value=False))
        self.enterContext(patch.object(server, 'watch_tmux_id', return_value='7:8'))
        self.entry = dict(id='%3', agent='codex', thread='t', cwd=str(self.root))
        self.enterContext(patch.object(server, 'fresh_sessions', return_value=[self.entry]))
        self.enterContext(patch.object(server, 'tab_folder', return_value=str(self.root)))
        self.verify = self.enterContext(patch.object(caller_pane, 'verify'))

    def request(self, method, body=None, *, cli=False, headers=None):
        handler = object.__new__(server.Handler)
        handler.path, handler.command = watches.PATH, method
        handler.client_address = ('127.0.0.1', 4321)
        data = json.dumps(body).encode() if body is not None else b''
        handler.rfile = io.BytesIO(data)
        handler.headers = {'Cookie': f'{auth.COOKIE}=credential', 'Host': '127.0.0.1:7683',
                           'Origin': 'http://127.0.0.1:7683', 'X-Codex-Mobile': '1', 'Content-Length': str(len(data))}
        if cli:
            handler.headers.update({'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': '%3', 'X-Tether-Hook': 'credential'})
        handler.headers.update(headers or {})
        handler.respond = Mock()
        (handler.do_POST if method == 'POST' else handler.do_GET)()
        return handler.respond.call_args.args

    def test_browser_write_scope_and_normal_auth_checks(self):
        add = dict(action='add', name='CI', cmd='echo event')
        self.assertEqual(self.request('POST', add)[0], 403)
        self.assertEqual(self.request('POST', add, cli=True)[0], 200)
        self.assertEqual(self.request('POST', dict(action='off', id='W1', cmd='echo injected'))[0], 403)
        for bad in ({'X-Codex-Mobile': ''}, {'Origin': 'https://elsewhere.test'}):
            self.assertEqual(self.request('POST', dict(action='off', id='W1'), headers=bad)[0], 403)
        self.assertEqual(self.request('GET', headers={'Cookie': ''})[0], 401)
        self.assertEqual(self.request('POST', dict(action='off', id='W1'), headers={'Cookie': ''})[0], 401)
        status, reply = self.request('GET')
        self.assertEqual(status, 200)
        self.assertEqual(reply['watches'][0]['cmd'], add['cmd'])
        off = self.request('POST', dict(action='off', id='W1'))[1]
        self.assertEqual((off['state'], off['cmd']), ('off', add['cmd']))  # the row keeps its command after a toggle
        on = self.request('POST', dict(action='on', id='W1'))[1]
        self.assertEqual((on['state'], on['cmd']), ('backoff', add['cmd']))
        self.assertEqual(self.request('POST', dict(action='remove', id='W1'))[1], {'id': 'W1', 'removed': True})

    def test_cli_pane_proof_and_changing_tmux_identity(self):
        add = dict(action='add', name='CI', cmd='echo event')
        for denied in ({'X-Tether-Pane': ''}, {'X-Tether-Pane': '3'}, {'X-Tether-Hook': 'wrong'}):
            self.assertEqual(self.request('POST', add, cli=True, headers=denied)[0], 403)
        self.verify.assert_not_called()
        for error, status in ((caller_pane.Mismatch, 403), (caller_pane.Unknown, 503)):
            self.verify.side_effect = error
            self.assertEqual(self.request('POST', add, cli=True)[0], status)
        self.verify.side_effect = None
        with patch.object(server, 'watch_tmux_id', side_effect=['7:8', '9:10']):
            self.assertEqual(self.request('POST', add, cli=True)[0], 503)
        self.assertEqual(watches.Store().list(), [])

    def test_cli_validation_and_owner_listing(self):
        add = dict(action='add', name='CI', cmd='echo event')
        for invalid in ({'name': ''}, {'name': 'a' * 61}, {'name': 'a\n'},
                        {'cmd': ''}, {'cmd': 'c' * 4001}, {'cmd': 'a\0'}, {'cmd': ['ls']},
                        {'cwd': '.'}, {'min_gap': True}, {'min_gap': 9}, {'min_gap': 86401}):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.request('POST', dict(add, **invalid), cli=True)[0], 400)
        self.assertEqual(self.request('POST', dict(add, name='A' * 60, cmd='c' * 4000), cli=True)[0], 200)
        row = self.request('POST', {'action': 'list'}, cli=True)[1]['watches'][0]
        self.assertEqual((row['id'], row['cmd']), ('W1', 'c' * 4000))
        self.entry['id'] = '%8'
        other = {'X-Tether-Pane': '%8'}
        self.assertEqual(self.request('POST', {'action': 'list'}, cli=True, headers=other)[1]['watches'], [])
        status, reply = self.request('POST', {'action': 'list', 'all': True}, cli=True, headers=other)
        self.assertEqual((status, reply['watches'][0]['id']), (200, 'W1'))
        self.assertEqual(self.request('POST', {'action': 'logs', 'id': 'W1'}, cli=True, headers=other)[0], 403)
        self.assertEqual(self.request('POST', {'action': 'adopt', 'id': 'W1'}, cli=True, headers=other)[1]['pane'], '%8')

    def test_successful_changes_audit_id_name_and_verified_actor(self):
        add = dict(action='add', name='CI', cmd='echo event')
        self.assertEqual(self.request('POST', add, cli=True)[0], 200)
        web = {'X-Tether-Client': 'web'}
        self.assertEqual(self.request('POST', dict(action='off', id='W1', cmd='change'), headers=web)[0], 403)
        for action in ('off', 'on'):
            self.assertEqual(self.request('POST', dict(action=action, id='W1'), headers=web)[0], 200)
        self.entry['id'] = '%8'
        self.assertEqual(self.request('POST', dict(action='adopt', id='W1'), cli=True, headers={'X-Tether-Pane': '%8'})[0], 200)
        self.assertEqual(self.request('POST', dict(action='remove', id='W1'), headers=web)[0], 200)
        records = sorted(audit.query()['entries'], key=lambda item: item['kind'])
        self.assertEqual([(r['kind'], r['actor']['source'], r['actor'].get('pane')) for r in records], [
            ('watch.add', 'agent-cli', '%3'), ('watch.adopt', 'agent-cli', '%8'),
            ('watch.off', 'ui', None), ('watch.on', 'ui', None), ('watch.remove', 'ui', None),
        ])
        for record in records:
            self.assertEqual(record['detail'], {'watch_id': 'W1', 'name': 'CI'})

    def test_cli_uses_http_client_and_reports_exit_codes(self):
        opener = Mock()
        opener.open.return_value = io.StringIO('{"id":"W3","spool":"/cache/events.log"}')
        with patch.dict(os.environ, {'TMUX_PANE': '%3'}), \
                patch.object(cli.agent_tab_cli, 'connection', return_value=(opener, 'request')) as connection, \
                redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(cli.main(['add', '--name', 'CI', '--cmd', 'echo event']), 0)
            self.assertEqual(stdout.getvalue(), 'W3 started. Events: /cache/events.log.\n')
            self.assertEqual(connection.call_args.args[1], watches.PATH)
            self.assertEqual(connection.call_args.args[0]['cwd'], os.getcwd())
            opener.open.side_effect = URLError('test connection refusal')
            self.assertEqual(cli.main(['list']), 3)
            self.assertIn('test connection refusal', stderr.getvalue())
            with self.assertRaises(SystemExit) as error:
                cli.main(['add', '--cmd', 'echo event'])
            self.assertEqual(error.exception.code, 2)


@unittest.skipUnless(sys.platform == 'linux' and shutil.which('tmux'), 'Needs Linux and tmux')
class LoopbackWatchTests(unittest.TestCase):
    def test_cli_over_http_proves_a_private_pane_and_spools_a_real_event(self):
        try:
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', 0))
        except PermissionError:
            self.skipTest('The sandbox blocks loopback sockets.')

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CACHE', root / 'cache'))
        token_file = root / 'token'
        token_file.write_text('test-watch-token')
        self.enterContext(patch.object(auth, 'TOKEN_FILE', token_file))
        self.enterContext(patch.object(auth, '_token', [None, '']))
        self.enterContext(patch.object(auth, 'MODE', 'token'))
        httpd = self.enterContext(server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler))
        tmux = private_tmux(self, 'tether-watch-', env={'MOBILE_TMUX_CONFIG': str(root),
                                                       'MOBILE_TMUX_PORT': str(httpd.server_port)})
        tmux_id = lambda: server.auto_resume.server_id(run=tmux.run)[1]
        real_verify = caller_pane.verify
        self.enterContext(patch.object(caller_pane, 'verify', partial(real_verify, pane_reader=lambda _: tmux.tmux(
            'list-panes', '-a', '-F', '#{pane_id} #{pane_pid}').stdout)))
        self.enterContext(patch.object(server, 'watch_tmux_id', tmux_id))

        def current():
            result = tmux.tmux('list-panes', '-a', '-F', '#{pane_id}')
            return [dict(id=pane, agent='codex', thread='fixture', cwd=str(root), writable=True, transcript='fixture')
                    for pane in result.stdout.splitlines()]

        self.enterContext(patch.object(server, 'fresh_sessions', current))
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        def stop_http():
            httpd.shutdown()
            thread.join(5)
            self.assertFalse(thread.is_alive())

        self.addCleanup(stop_http)
        output = root / 'cli.out'
        cli_command = shlex.join((sys.executable, str(Path(cli.__file__).resolve()), 'add', '--name', 'Live CI',
                                  '--cmd', 'echo test-event; exec sleep 60'))
        ready = shlex.join((paths.TMUX, '-S', tmux.socket, 'wait-for', '-S', 'registered'))
        command = f'{cli_command} >{shlex.quote(str(output))} 2>&1; {ready}; exec sleep 60'
        result = tmux.tmux('new-session', '-d', '-s', 'watch', '-c', str(root), command)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = tmux.tmux('wait-for', 'registered')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('W1 started. Events:', output.read_text())

        submit = Mock()
        store = watches.Store()
        runner = watches.Runner(store, entries=current, fresh=current, tmux_id=tmux_id,
                                status=lambda _: {'state': 'Idle'}, fresh_status=lambda _: {'state': 'Idle'},
                                lock=threading.Lock(),
                                submit_locked=submit, track=lambda entry, text, label, kind: nullcontext(text), send_gap=6)
        self.addCleanup(runner.stop)
        self.assertTrue(runner.claim())
        runner.tick()
        child = runner.child['W1'][0]
        self.assertTrue(select.select([child.stdout], [], [], 5)[0], 'The script did not print its event.')
        runner.tick()
        runner.tick()
        submit.assert_called_once()
        self.assertIn('(lines 1-1)', submit.call_args.args[0])
        self.assertNotIn('test-event', submit.call_args.args[0])
        self.assertEqual(store.list()[0]['delivered'], 1)


class WatchSourceTests(unittest.TestCase):
    def test_antigravity_matches_both_whole_templates_and_skips_user_turn(self):
        entry = {'agent': 'antigravity'}
        watch = {'id': 'W3', 'name': 'CI "pull"', 'delivered': 0, 'written': 1,
                 'offset': 0, 'previous_offset': None}
        directory = watches.Store().directory('W3')
        for fields in ({}, {'crash_alert': True, 'last_error': 'test error'},
                       {'offset': 1, 'previous_offset': 0, 'written': 2},
                       {'offset': 1, 'previous_offset': 0},
                       {'offset': 2, 'previous_offset': 1, 'written': 3}):
            text = watches._prompt(dict(watch, **fields), directory)
            records = [{'type': 'USER_INPUT', 'step_index': 1, 'content': f'<USER_REQUEST>{text}</USER_REQUEST>'},
                       {'type': 'AGENT_RESPONSE', 'step_index': 2, 'content': 'Handled.'}]
            self.assertEqual(review_links.prompt_source(entry, records[0], text), 'watch')
            self.assertEqual(notification_priority.turn_source('antigravity', records, entry=entry), 'watch')
            latest = notification_priority.turn_source('antigravity', records, entry=entry, latest_user=True,
                                                       with_time=True)
            self.assertIsNone(latest[1])
            self.assertEqual(notification_priority.classify('finished', 'antigravity', records, 'Handled.',
                                                            entry=entry)[0], 'low')
            self.assertEqual(injected_prompts.mark(entry, [{'role': 'user', 'text': text}])[0]['prompt'], 'watch')
            self.assertIsNone(review_links.prompt_source(entry, records[0], text + ' A real user follow-up.'))


class ListingWatchTests(unittest.TestCase):
    def test_listing_names_the_on_watches_each_pane_owns_on_this_tmux_only(self):
        # B1244: the waiting line shows a tab's watches; a parked watch's pane ID may belong to a new tab now
        def watch(number, pane, **changes):
            return dict({'id': f'W{number}', 'name': f'watch {number}', 'pane': pane, 'tmux': 'T1', 'enabled': True,
                         'state': 'running', 'last_event_at': 100 + number, 'cmd': 'secret'}, **changes)
        rows = [watch(1, '%1'), watch(2, '%1', state='failed', last_event_at=None), watch(3, '%2', tmux='T2'),
                watch(4, '%3', enabled=False, state='off'), watch(5, '%4', state='parked'), watch(6, '%5', state='backoff')]
        with patch.object(server, 'watch_tmux_id', return_value='T1'), \
                patch.object(watches, 'Store', return_value=Mock(list=Mock(return_value=rows))):
            self.assertEqual(server.listing_watches(), {
                '%1': [{'id': 'W1', 'name': 'watch 1', 'state': 'running', 'last_event_at': 101},
                       {'id': 'W2', 'name': 'watch 2', 'state': 'failed', 'last_event_at': None}],
                '%5': [{'id': 'W6', 'name': 'watch 6', 'state': 'backoff', 'last_event_at': 106}]})
        with patch.object(server, 'watch_tmux_id', return_value=None):
            self.assertEqual(server.listing_watches(), {})
        with patch.object(server, 'watch_tmux_id', return_value='T1'), \
                patch.object(watches, 'Store', side_effect=OSError('store gone')):
            self.assertEqual(server.listing_watches(), {})


if __name__ == '__main__':
    unittest.main()

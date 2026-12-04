"""Exercise terminal fallbacks with captured screens and fake tmux and backlog calls."""
import unittest_isolated  # noqa: F401
from collections import OrderedDict
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import queue
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import ask_bridge
import backlog
import fallback_recorder as recorder
import paths
import prompt_actions
import terminal_input

FIXTURES = Path(__file__).with_name('fixtures')
FRAME = FIXTURES / 'claude_2.1.334_ask_preview' / 'q1-47.ansi'
ENTRY = dict(id='%71', agent='claude', agent_version='2.1.334', writable=True, owner_pid=123)


class FallbackRecorderTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        temp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.root = temp / 'fallbacks'
        self.home = temp / 'home'
        self.home_alias = temp / 'alias'
        self.home.mkdir()
        self.home_alias.symlink_to(self.home, target_is_directory=True)
        stack.enter_context(patch.dict(os.environ, TETHER_FALLBACKS=str(self.root), TETHER_FALLBACK_PROJECT=''))
        stack.enter_context(patch.object(paths, 'HOME', self.home_alias))
        stack.enter_context(patch.object(recorder.socket, 'gethostname', return_value='deskbox'))
        stack.enter_context(patch.object(recorder.socket, 'getfqdn', return_value='deskbox.example'))
        stack.enter_context(patch.object(recorder.getpass, 'getuser', return_value='operator'))
        stack.enter_context(patch.multiple(recorder, _enabled=False, _seen=OrderedDict(), _pending=set(),
                                           _handled=OrderedDict()))
        self.submit = stack.enter_context(patch.object(recorder, '_submit'))
        self.backlog = Mock(side_effect=self.file_item)
        self.run = Mock(return_value=subprocess.CompletedProcess([], 0, '47\t40\n', ''))
        self.now = 1_733_200_000
        self.clock = lambda: self.now
        self.screen = FRAME.read_text(encoding='utf-8')
        self.status = {'state': 'Input needed', 'approval': None,
                       'attention': {'id': 'card-id', 'reason': 'menu', 'menu_verified': False, 'text': 'Card title'}}

    def file_item(self, title, *, before_write, **_):
        line = f'- [ ] {title} #B{self.backlog.call_count}'
        before_write(line)
        return line

    def observe(self, screen=None, status=None, entry=ENTRY):
        recorder.enable()
        screen = self.screen if screen is None else screen
        status = self.status if status is None else status
        recorder.observe(entry, status, screen, now=0)
        recorder.observe(entry, status, screen, now=terminal_input.ATTENTION_DELAY)
        return self.submit.call_args.args[0]

    def record(self, job):
        return recorder.record(job, run=self.run, file_item=self.backlog, clock=self.clock)

    def meta(self, job):
        return json.loads((self.folder(job) / 'meta.json').read_text())

    def folder(self, job):
        return self.root / job.digest[:16]

    def index(self):
        return json.loads((self.root / 'index.json').read_text())

    def fixture_status(self, screen, overlay=None):
        run = Mock(return_value=subprocess.CompletedProcess([], 0, screen, ''))
        with patch.object(terminal_input, 'capture_quota_notices'), patch.object(terminal_input, '_attention_seen', {}), \
                patch.object(ask_bridge, 'overlay', side_effect=overlay or (lambda entry, status: status)), \
                patch.object(terminal_input.claude_hooks, 'crons', return_value=[{'id': 'one'}]):
            status = terminal_input.live_status(ENTRY, run)
        run.assert_called_once_with([paths.TMUX, 'capture-pane', '-e', '-p', '-t', ENTRY['id']],
                                    check=True, capture_output=True, text=True, timeout=5)
        return status

    def test_unverified_fixture_saves_capture_and_files_project_item(self):
        status = self.fixture_status(self.screen)
        self.assertEqual(status['attention']['reason'], 'menu')
        self.assertFalse(status['attention']['menu_verified'])
        job = self.observe(status=status)
        self.record(job)
        folder = self.folder(job)
        meta = self.meta(job)
        self.assertEqual((meta['agent'], meta['version'], meta['kind']), ('claude', '2.1.334', 'unverified-menu'))
        self.assertEqual((meta['pane_width'], meta['pane_height']), (47, 40))
        self.assertEqual((meta['count'], meta['digest'], meta['backlog_id']), (1, job.digest, 'B1'))
        self.assertEqual(meta['first_time'], meta['last_time'])
        self.assertNotIn('id', meta['attention'])
        self.assertNotIn('id', meta['attention']['ask_current']['options'][0])
        self.assertEqual((folder / 'screen.txt').read_text(), prompt_actions.plain(self.screen))
        self.assertEqual((folder / 'screen.ansi').read_text(), self.screen)
        for path in (folder, self.root, *folder.iterdir(), self.root / 'index.json'):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o600)
        self.assertEqual(stat.S_IMODE((self.root / '.writer.lock').stat().st_mode), 0o200)  # B605
        self.assertFalse((self.root / '.lock').exists())  # earlier versions' lock: never made now
        self.run.assert_called_once_with(
            [paths.TMUX, 'display-message', '-p', '-t', ENTRY['id'], '#{pane_width}\t#{pane_height}'],
            check=True, capture_output=True, text=True, timeout=5)
        self.backlog.assert_called_once()
        args, kwargs = self.backlog.call_args
        self.assertEqual(args, ('Terminal fallback: claude 2.1.334 Enter to select · ↑/↓ to navigate · n to add notes · '
                                'Tab to switch questions · E',))
        self.assertEqual((kwargs['project'], kwargs['source'], kwargs['literal']), ('tether', 'fallback recorder', True))
        self.assertEqual(kwargs['details'][:3], ('Kind: unverified-menu', f'Capture: {folder}', f'Digest: {job.digest}'))
        self.assertIn('server/fixtures/', kwargs['details'][3])

    def test_repeated_and_reworded_shape_only_update_count_and_time(self):
        job = self.observe()
        self.record(job)
        changed = self.screen.replace('How should pills open?', 'Which layout is best?').replace('Many open, like', 'Another choice')
        self.assertNotEqual(changed, self.screen)
        digest = recorder.shape_digest(job.agent, job.version, job.kind, changed.rstrip().splitlines())
        self.assertEqual(digest, job.digest)
        self.now += 60
        self.record(job)
        self.record(replace(job, screen=changed))
        meta = self.meta(job)
        self.assertEqual(meta['count'], 3)
        self.assertNotEqual(meta['first_time'], meta['last_time'])
        self.assertEqual((self.folder(job) / 'screen.ansi').read_text(), self.screen)
        self.assertEqual(list(self.index()['shapes']), [job.digest])
        self.backlog.assert_called_once()

    def test_digest_of_real_narrow_and_wide_menus(self):
        def digest(name):
            screen = (FIXTURES / name).read_text()
            return recorder.shape_digest('codex', '0.170.0', 'unverified-menu', screen.rstrip().splitlines())
        narrow = digest('codex_0.170.0_narrow_menus/update-18.ansi')
        wide = digest('codex_0.170.0_narrow_menus/update-40.ansi')
        self.assertEqual(narrow, wide)
        self.assertNotEqual(wide, digest('codex_0.170.0_menus/effort-120.ansi'))

    def test_digest_uses_only_tail_shape_footer_agent_version_and_kind(self):
        def digest(rows, agent='claude', version='1.0.0', kind='unverified-menu'):
            return recorder.shape_digest(agent, version, kind, rows)
        rows = ['╭──╮', '│ Arbitrary question │', '╰──╯', '────', '❯ 1. First', '  2. Second',
                '› Move here', '›', '', 'Enter to confirm · Esc to cancel in 5s']
        same = rows[:5] + ['  7) Another question', '  8. Third option'] + rows[6:]
        same[-1] = '  \x1b[32mEnter to confirm   · Esc to cancel in 12s\x1b[0m'
        self.assertEqual(digest(rows), digest(same))
        self.assertEqual(digest(['❯ old command'] + rows * 3), digest(rows * 3))
        for other in (digest(rows, 'codex'), digest(rows, version='1.0.1'), digest(rows, kind='no-input-box'),
                      digest(rows[:-1] + ['Enter to confirm · Esc to go back']), digest(rows[:8] + ['────'] + rows[8:])):
            self.assertNotEqual(digest(rows), other)
        # The rows above the options are conversation, question or title text: a narrow pane hides them.
        self.assertEqual(digest(rows), digest(rows[:4] + ['Which layout?', '────'] + rows[4:]))

    def test_dialog_digest_ignores_conversation_above_and_pane_width(self):
        # The shape of Claude 2.1.336's "Switch model?" dialog at 120 and 47 columns, under different conversations.
        def dialog(width, above):
            body = 'This conversation is cached for the current model. Switching to Fable 5.2 means the history is re-read.'
            rows = [body[at:at + width - 2] for at in range(0, len(body), width - 2)]
            return [*above, '', '▔' * width, '  Switch model?', '  Your next response will be slower', '',
                    *('  ' + row for row in rows), '', '  ❯ 1. Yes, switch to Fable 5.2', '    2. No, go back', '',
                    '  Enter to confirm · Esc to cancel']
        wide = dialog(120, ['✻ Brewed for 4s', '', '❯ /model', '  ⎿  Kept model as Opus 5.5'])
        narrow = dialog(47, ['❯ /model', '  ⎿  Set model to Fable 5.2', '', '⏺ A reply with', '  two rows.'])
        digest = lambda rows: recorder.shape_digest('claude', '2.1.336', 'unverified-menu', rows)
        self.assertEqual(digest(wide), digest(narrow))
        self.assertNotEqual(digest(wide), digest(wide[:-1] + ['  Enter to switch · Esc to cancel']))
        self.run.return_value.stdout = '120\t40\n'
        job = self.observe('\n'.join(wide))
        self.record(job)
        self.assertEqual(self.backlog.call_args.args[0],
                         'Terminal fallback: claude 2.1.334 Switch model? · Enter to confirm · Esc to cancel')

    def test_real_question_at_two_widths_and_numbered_rows_above_a_dialog(self):
        def digest(screen):
            return recorder.shape_digest('claude', '2.1.334', 'unverified-menu', prompt_actions.plain(screen).splitlines())
        # One screen at a wide and a phone width: a preview box beside the options changes their order and count.
        for name in ('claude_2.1.334_ask_preview/q1', 'claude_2.1.334_ask_preview/tall4-opt4',
                     'claude_2.1.334_ask_preview/multi-review', 'claude_2.1.334_ask_preview/wrap3-opt3',
                     'claude_2.1.334_ask_preview/wrap3', 'claude_2.1.334_ask_preview/tall4-chat',
                     'claude_2.1.335_ask_gutter/multi84',
                     'claude_2.1.335_ask_free/freerow-text'):
            with self.subTest(name):
                self.assertEqual(digest((FIXTURES / f'{name}-120.ansi').read_text()),
                                 digest((FIXTURES / f'{name}-47.ansi').read_text()))
        preview = FIXTURES / 'claude_2.1.334_ask_preview'
        self.assertNotEqual(digest((preview / 'q1-120.ansi').read_text()), digest((preview / 'multi-review-120.ansi').read_text()))
        dialog = ['', '▔' * 47, '  Switch model?', '', '  ❯ 1. Yes, switch', '    2. No, go back', '',
                  '  Enter to confirm · Esc to cancel']
        self.assertEqual(digest('\n'.join(['Earlier reply', '1. Old item', *dialog])), digest('\n'.join(dialog)))

    def test_codex_transcript_is_read_on_the_worker_not_the_request(self):
        entry = dict(ENTRY, agent='codex', agent_version=None, transcript='/rollout.jsonl', process_start=5)
        status = dict(self.status, attention={'id': 'card-id', 'reason': 'no-input-box', 'text': 'x'})
        with patch.object(terminal_input, '_agent_version', return_value='0.172.0') as version:
            job = self.observe('Some screen\n', status, entry)
            version.assert_not_called()
            self.assertEqual((job.version, job.transcript), (None, '/rollout.jsonl'))
            self.record(job)
        version.assert_called_once_with({'agent': 'codex', 'transcript': '/rollout.jsonl'})
        digest = recorder.shape_digest('codex', '0.172.0', 'no-input-box', ['Some screen'])
        self.assertEqual(self.index()['shapes'][digest]['version'], '0.172.0')
        self.assertIn('codex 0.172.0', self.backlog.call_args.args[0])

    def test_reserved_item_that_the_backlog_never_saved_is_filed_after_eviction(self):
        job = self.observe()

        def reserve_then_fail(title, *, before_write, **_):
            before_write('- [ ] Reserved #B42')
            raise OSError('Backlog write failed')

        with patch.object(backlog, 'add', side_effect=reserve_then_fail), \
                patch.object(backlog, 'has_id', return_value=False) as has_id, patch.object(recorder, 'SHAPE_LIMIT', 2):
            with self.assertRaisesRegex(OSError, 'Backlog write failed'):
                recorder.record(job, run=self.run, clock=self.clock)
            for number in range(2):
                self.now += 1
                self.record(replace(job, digest=f'{number:016x}' * 4))
            self.assertNotIn(job.digest, self.index()['shapes'])
            self.now += 1
            with patch.object(backlog, 'add', side_effect=lambda title, *, before_write, **_: before_write('- [ ] X #B43')):
                recorder.record(job, run=self.run, clock=self.clock)
        has_id.assert_called_once_with('B42')
        self.assertEqual(self.meta(job)['backlog_id'], 'B43')
        self.assertEqual(self.index()['filed'][job.digest], {'id': 'B43'})

    def test_shape_evicted_from_captures_is_never_filed_again(self):
        first = self.observe()
        self.record(first)
        for number in range(recorder.SHAPE_LIMIT):
            self.now += 1
            self.record(replace(first, digest=f'{number:016x}' * 4))
        self.assertNotIn(first.digest, self.index()['shapes'])
        self.now += recorder.DAY
        self.record(first)
        digests = [call.kwargs['details'][2] for call in self.backlog.call_args_list]
        self.assertEqual(digests.count(f'Digest: {first.digest}'), 1)
        self.assertEqual(self.meta(first)['backlog_id'], 'B1')

    def test_scrub_uses_the_captured_width_and_ends_a_path_at_a_full_stop(self):
        self.run.return_value.stdout = '120\t40\n'  # the pane grew after the capture
        row = ' ' * (len(str(self.home)) + 20) + str(self.home)[:8]  # a full-width row: the widest in the capture
        screen = '\n'.join([row, str(self.home)[8:] + '/project', f'Path: {self.home}.', f'{self.home}.bak/x'])
        status = dict(self.status, attention=dict(self.status['attention'], text=f'Path: {self.home}.'))
        job = self.observe(screen, status)
        self.record(job)
        plain = (self.folder(job) / 'screen.txt').read_text()
        self.assertNotIn(str(self.home)[8:], plain)
        self.assertIn('~\n/project', plain)
        self.assertIn('Path: ~.', plain)
        self.assertIn('~.bak/x', plain)  # another folder that starts with the home name: not the home folder
        self.assertEqual(self.meta(job)['attention']['text'], 'Path: ~.')

    def test_scrub_finds_a_home_path_that_ends_a_full_width_row(self):
        home = '/srv/users/operator'  # not under /tmp, so only the home rule can scrub it
        self.enterContext(patch.object(paths, 'HOME', Path(home)))
        screen = ' ' * 34 + home + '\nNext line'  # the widest row: joined to the next row for wrapped paths
        status = dict(self.status, attention=dict(self.status['attention'], text=screen))
        job = self.observe(screen, status)
        self.record(job)
        for text in ((self.folder(job) / 'screen.txt').read_text(), self.meta(job)['attention']['text']):
            self.assertEqual(text.rstrip('\n'), ' ' * 34 + '~\nNext line')

    def test_scrub_finds_a_user_name_on_the_row_after_its_slash(self):
        self.enterContext(patch.object(paths, 'HOME', Path('/srv/users/operator')))
        screen = ' ' * 42 + '/srv/\noperator\n' + ' ' * 43 + 'oper\nator/x\nThe operator'
        status = dict(self.status, attention=dict(self.status['attention'], text=screen))
        job = self.observe(screen, status)
        self.record(job)
        for text in ((self.folder(job) / 'screen.txt').read_text(), (self.folder(job) / 'screen.ansi').read_text(),
                     self.meta(job)['attention']['text']):
            self.assertEqual(text.rstrip('\n'), ' ' * 42 + '/srv/\nUSER\n' + ' ' * 43 + 'USER\n/x\nThe operator')

    def test_scrub_finds_a_home_path_that_wraps_and_ends_at_a_row_break(self):
        home = '/srv/' + 'a' * 35  # 40 characters: two full 20-column rows
        self.enterContext(patch.object(paths, 'HOME', Path(home)))
        screen = f'{home[:20]}\n{home[20:]}\nNext line'  # two full 20-column rows, then a short row
        status = dict(self.status, attention=dict(self.status['attention'], text=screen))
        job = self.observe(screen, status)
        self.record(job)
        for text in ((self.folder(job) / 'screen.txt').read_text(), (self.folder(job) / 'screen.ansi').read_text(),
                     self.meta(job)['attention']['text']):
            self.assertNotIn('aaaa', text)
            self.assertEqual(text.rstrip('\n'), '~\n\nNext line')

    def test_screen_without_footer_or_title_is_named_by_its_bottom_row(self):
        # Claude 2.1.336 with its external editor (ctrl+g) open: vim fills the pane, so there is no input box.
        screen = '\n'.join(['~'] * 20 + ['"/tmp/x/claude-prompt.md" 0L, 0B          0,0-1         All'])
        status = dict(self.status, attention={'id': 'card-id', 'reason': 'no-input-box', 'text': screen})
        job = self.observe(screen, status)
        self.assertEqual(job.kind, 'no-input-box')
        self.record(job)
        self.assertEqual(self.backlog.call_args.args[0],
                         'Terminal fallback: claude 2.1.334 "/tmp/…" 0L, 0B 0,0-1 All')

    def test_canary_tab_records_nothing(self):
        recorder.enable()
        entry = dict(ENTRY, canary=True)
        recorder.observe(entry, self.status, self.screen, now=0)
        recorder.observe(entry, self.status, self.screen, now=terminal_input.ATTENTION_DELAY)
        self.submit.assert_not_called()
        self.assertFalse(recorder._seen)

    def test_failed_record_waits_an_hour_before_another_try(self):
        job = self.observe()
        jobs = Mock(get=Mock(side_effect=[job, SystemExit]))
        with patch.object(recorder, '_jobs', jobs), patch.object(recorder, 'record', side_effect=OSError('disk full')), \
                patch.object(recorder.time, 'time', return_value=100), self.assertLogs(recorder.LOG, 'ERROR'), \
                self.assertRaises(SystemExit):
            recorder._work()
        self.assertEqual(recorder._handled[job.digest], 100 + 3600)

    def test_scrubs_wrapped_and_styled_paths_and_nested_strings(self):
        width = len(str(self.home)) + 10
        self.run.return_value.stdout = f'{width}\t40\n'
        wrapped = '>          ' + str(self.home)[:-1] + '\n' + str(self.home)[-1:] + '/x'
        self.assertEqual(terminal_input._terminal_columns(wrapped.split('\n')[0]), width)
        screen = '\n'.join((wrapped.replace('/hom', '/h\x1b[32mom'), str(self.home_alias) + '/first',
                            f'({self.home_alias}):', '/tmp/x/y', '/private/tmp/a/b', '"/tmp/with spaces"',
                            '/srv/operator/work', 'operator/work', 'desk\x1b[31mbox.example',
                            'DESKBOX', 'operator can answer'))
        status = dict(self.status, attention=dict(self.status['attention'], text=screen,
                                                 extra=[{'prompt_id': 'secret-id', 'text': str(self.home) + '/x'}]))
        job = self.observe(screen, status)
        self.record(job)
        meta = self.meta(job)
        contents = [(self.folder(job) / name).read_text() for name in ('screen.ansi', 'screen.txt')]
        for content in (*contents, meta['attention']['text']):
            plain = prompt_actions.plain(content)
            for private in (str(self.home), str(self.home_alias), 'deskbox', 'operator/work', '/tmp/x', 'tmp/a',
                            'with spaces'):
                self.assertNotIn(private, plain.replace('\n', '').lower())
            self.assertIn('~\n/x', plain)
            self.assertIn('~/first', plain)
            self.assertIn('(~):', plain)
            self.assertEqual(plain.count('/tmp/…'), 3)
            self.assertEqual(plain.count('HOST'), 2)
            self.assertIn('/srv/USER/work', plain)
            self.assertIn('\nUSER/work', plain)
            self.assertIn('operator can answer', plain)
        self.assertEqual(meta['attention']['extra'], [{'text': '~/x'}])

    def test_excluded_final_statuses_never_reach_queue(self):
        recorder.enable()
        excluded = [
            dict(self.status, attention=dict(self.status['attention'], menu_verified='revision')),
            dict(self.status, approval={'id': 'approval'}),
            dict(self.status, attention=dict(self.status['attention'], askBridge=None)),
            {'state': 'Idle'},
            dict(self.status, attention={'reason': 'prompt'}),
        ]
        for status in excluded:
            with self.subTest(status=status):
                recorder.observe(ENTRY, status, self.screen, now=0)
                recorder.observe(ENTRY, status, self.screen, now=terminal_input.ATTENTION_DELAY)
        self.submit.assert_not_called()

    def test_persistence_resets_when_the_fallback_disappears(self):
        recorder.enable()
        delay = terminal_input.ATTENTION_DELAY
        recorder.observe(ENTRY, self.status, self.screen, now=0)
        recorder.observe(ENTRY, self.status, self.screen, now=delay - 0.1)
        self.submit.assert_not_called()
        recorder.observe(ENTRY, {'state': 'Idle'}, self.screen, now=delay)
        recorder.observe(ENTRY, self.status, self.screen, now=2 * delay)
        self.submit.assert_not_called()
        recorder.observe(ENTRY, self.status, self.screen, now=3 * delay)
        recorder.observe(dict(ENTRY, id='%72'), self.status, self.screen, now=4 * delay)
        recorder.observe(dict(ENTRY, id='%72'), self.status, self.screen, now=5 * delay)
        self.submit.assert_called_once()

    def test_full_queue_drops_sample_without_reserving_digest(self):
        recorder.enable()
        self.submit.side_effect = [queue.Full, None]
        delay = terminal_input.ATTENTION_DELAY
        recorder.observe(ENTRY, self.status, self.screen, now=0)
        recorder.observe(ENTRY, self.status, self.screen, now=delay)
        self.assertFalse(recorder._pending)
        recorder.observe(ENTRY, self.status, self.screen, now=delay + 1)
        self.assertEqual(len(recorder._pending), 1)

    def test_rolling_cap_and_same_process_retry(self):
        template = self.observe()
        first = self.now
        for number in range(5):
            self.record(replace(template, digest=f'{number:016x}' * 4))
            self.now += 10
        retry = self.record(template)
        self.assertEqual(retry, first + recorder.DAY)
        self.assertIsNone(self.meta(template)['backlog_id'])
        self.assertEqual(self.backlog.call_count, 5)
        recorder._pending.clear()
        recorder._handled[template.digest] = retry
        delay = terminal_input.ATTENTION_DELAY
        self.now = retry - 1
        with patch.object(recorder.time, 'time', self.clock):
            recorder.observe(ENTRY, self.status, self.screen, now=delay + 1)
            self.submit.assert_called_once()
            self.now = retry
            recorder.observe(ENTRY, self.status, self.screen, now=delay + 2)
        self.assertEqual(self.submit.call_count, 2)
        self.record(self.submit.call_args.args[0])
        self.assertEqual(self.backlog.call_count, 6)
        self.assertEqual(self.meta(template)['backlog_id'], 'B6')
        self.assertEqual(self.meta(template)['count'], 2)

    def test_reservation_survives_a_failure_after_backlog_save(self):
        job = self.observe()

        def save_then_fail(*args, before_write, **kwargs):
            before_write('- [ ] Reserved #B42')
            self.assertEqual(self.index()['filed'][job.digest], {'id': 'B42', 'pending': True})
            raise OSError('Failed after backlog save')

        with patch.object(backlog, 'add', side_effect=save_then_fail) as add, \
                patch.object(backlog, 'has_id', return_value=True) as has_id:
            with self.assertRaisesRegex(OSError, 'Failed after backlog save'):
                recorder.record(job, run=self.run, clock=self.clock)
            recorder.record(job, run=self.run, clock=self.clock)
        add.assert_called_once()
        has_id.assert_called_once_with('B42')
        self.assertEqual(self.meta(job)['backlog_id'], 'B42')

    def test_disabled_observer_does_nothing(self):
        recorder.observe(ENTRY, self.status, self.screen, now=0)
        recorder.observe(ENTRY, self.status, self.screen, now=terminal_input.ATTENTION_DELAY)
        self.submit.assert_not_called()
        self.assertFalse(recorder._seen)
        self.assertFalse(self.root.exists())

    def test_newest_200_bound_removes_old_folder(self):
        template = replace(self.observe(), screen='Pick a color\n')
        jobs = [replace(template, digest=f'{number:016x}' * 4) for number in range(201)]
        for job in jobs[:-1]:
            self.record(job)
            self.now += 1
        self.record(jobs[0])
        self.now += 1
        self.record(jobs[-1])
        self.assertEqual(len(self.index()['shapes']), 200)
        self.assertTrue(self.folder(jobs[0]).exists())
        self.assertFalse(self.folder(jobs[1]).exists())
        self.assertTrue(self.folder(jobs[-1]).exists())

    def test_sign_in_screen_and_card_text_are_withheld(self):
        screen = 'Please sig\x1b[32mn\n in.\n1234-5678\n'
        status = dict(self.status, attention={'reason': 'no-input-box', 'text': screen})
        job = self.observe(screen, status)
        self.record(job)
        self.assertEqual(job.kind, 'no-input-box')
        for name in ('screen.txt', 'screen.ansi'):
            self.assertEqual((self.folder(job) / name).read_text(), recorder.WITHHELD + '\n')
        self.assertEqual(self.meta(job)['attention'], {'reason': 'no-input-box', 'text': recorder.WITHHELD})
        self.assertNotIn('1234-5678', str(self.backlog.call_args))
        self.assertEqual(self.index()['shapes'][job.digest]['count'], 1)

    def test_byte_cap_and_missing_tmux_size(self):
        screen = '色' * recorder.CAPTURE_LIMIT
        job = self.observe(screen, entry=dict(ENTRY, agent_version=None))
        self.run.side_effect = subprocess.TimeoutExpired('tmux', 5)
        with patch.dict(os.environ, TETHER_FALLBACK_PROJECT='alternate'):
            self.record(job)
        for name in ('screen.txt', 'screen.ansi'):
            capture = self.folder(job) / name
            self.assertLessEqual(capture.stat().st_size, recorder.CAPTURE_LIMIT)
            self.assertTrue(capture.read_text().endswith('色'))
        meta = self.meta(job)
        self.assertEqual((meta['pane_width'], meta['pane_height']), (None, None))
        self.assertIn('unknown version Card title', self.backlog.call_args.args[0])
        self.assertEqual(self.backlog.call_args.kwargs['project'], 'alternate')

    def test_hook_uses_final_status_and_contains_recorder_errors(self):
        def overlay(entry, status):
            return dict(status, from_overlay=True)

        with patch.object(recorder, 'observe', side_effect=RuntimeError('Recorder failed')) as observe, \
                self.assertLogs('terminal_input', level='ERROR') as log:
            status = self.fixture_status(self.screen, overlay)
        observe.assert_called_once_with(ENTRY, status, self.screen)
        self.assertTrue(status['from_overlay'])
        self.assertEqual(status['crons'], [{'id': 'one'}])
        self.assertIn('Recorder failed', log.output[0])
        self.assertEqual(status, self.fixture_status(self.screen, overlay))

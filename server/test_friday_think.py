"""Thinking store, launch, and routes with a fake tmux and controlled clock."""
import unittest_isolated  # noqa: F401
from contextlib import nullcontext
from dataclasses import replace
from io import BytesIO
import hashlib
import json
import shlex
import os
from pathlib import Path
from subprocess import CompletedProcess
import threading
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import friday_drafts as drafts
import friday_notes as notes
import friday_think as think
import paths
import projects
import restart_tab
import server
from test_friday_drafts import NOW, REUSED, TARGET, THREAD, agent

SPOKEN = 'Try the simple option.'
REPLY = 'The long answer.\n\n```tether-speak\nTry  the simple\noption.\n```'
PANE = '%12'
STAMP = ['900:1000', PANE, '$3', '112']


class SkillRequestedTests(unittest.TestCase):
    def test_matches_skill_phrases_and_compact_names(self):
        for skill, words in (
                ('/grill-me', 'Grill me on the rollout plan.'),
                ('/grill-me', 'Grill me on the notification notes.'),
                ('/grill-me', 'Please GRILL--ME on the plan.'),
                ('/wayfinder', 'Use way finder for this'),
                ('/wayfinder', 'use wayfinder'),
                ('/to-spec', 'turn it into a spec with to spec'),
                ('/to-spec', 'Use tospec here.')):
            with self.subTest(skill=skill, words=words):
                self.assertTrue(think.skill_requested(skill, words))

    def test_requires_whole_words_that_name_the_skill(self):
        for skill, words in (
                *((skill, 'I want the review shorter.') for skill in think.PLANNING_SKILLS),
                ('/to-spec', 'Can you specify the scope'),
                ('/to-spec', 'I want to specify the scope.'),
                ('/to-spec', 'Use tospecify here.'),
                ('/grill-me', 'grilling')):
            with self.subTest(skill=skill, words=words):
                self.assertFalse(think.skill_requested(skill, words))

    def test_negation_anywhere_drops_a_named_skill(self):
        for skill, words in (
                ('/wayfinder', 'Do not use wayfinder for this review'),
                ('/grill-me', 'Grill me, but without the docs'),
                ('/to-spec', 'No to spec yet'),
                ('/wayfinder', "Don't use wayfinder"),
                ('/wayfinder', 'Don’t use wayfinder'),
                ('/wayfinder', 'Dont use wayfinder'),
                ('/wayfinder', 'Never use wayfinder'),
                ('/wayfinder', 'Use wayfinder, not the old map')):
            with self.subTest(words=words):
                self.assertFalse(think.skill_requested(skill, words))


class ThinkingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'HOME', self.root / 'user'))
        self.enterContext(patch.object(paths, 'TETHER', self.root / 'tether'))
        self.enterContext(patch.object(paths, 'CLAUDE_JSON', self.root / 'claude.json'))
        self.enterContext(patch.object(think, '_last_sweep', float('-inf')))
        self.enterContext(patch.object(think, '_tickets', {}))
        self.enterContext(patch.object(think, '_ticket_outcomes', {}))
        self.enterContext(patch.object(drafts.helper_close.groups, 'closing', return_value=nullcontext()))
        self.enterContext(patch.object(drafts.helper_close.auto_resume, 'forget_pane'))
        self.enterContext(patch.object(drafts.helper_close, 'release_reviews'))
        self.enterContext(patch.object(drafts.uuid, 'uuid4', return_value=THREAD))
        self.enterContext(patch.object(drafts.terminal_input, 'idle_shell_prompt', return_value='$'))
        self.capture = self.enterContext(patch.object(drafts.terminal_input, 'capture', return_value=''))
        self.launch = self.enterContext(patch.object(drafts.terminal_input, 'start_agent', side_effect=self.launch_agent))
        self.folder = paths.friday_notes()
        self.file = self.folder / 'think.json'
        self.jobs, self.panes, self.kills = [], {}, []
        self.now, self.elapsed = NOW, 0
        self.call_started = self.enterContext(patch.object(think.friday_proxy, 'call_started', return_value=NOW))
        self.stamp = STAMP[:]
        self.send = Mock()
        self.read = Mock(return_value=REPLY)
        self.reply_reader = Mock(return_value=self.read)
        self.trust(projects.root())
        self.run = Mock(side_effect=self.tmux)
        self.runtime = drafts.Runtime(
            entries=lambda: list(self.panes.values()), folder=lambda entry: entry['cwd'],
            status=Mock(return_value={'state': 'Idle'}), send=self.send, reply_reader=self.reply_reader,
            lock=threading.Lock(), invalidate=Mock(), run=self.run, clock=lambda: self.now,
            monotonic=lambda: self.elapsed, wait=self.advance, spawn=self.jobs.append)
        self.enterContext(patch.object(server, 'friday_draft_runtime', return_value=self.runtime))

    def trust(self, path):
        paths.CLAUDE_JSON.write_text(json.dumps({'projects': {str(path): {'hasTrustDialogAccepted': True}}}))

    def tmux(self, argv, **kwargs):
        command = argv[argv.index(paths.TMUX) + 1:]
        kind = command[0]
        if kind == 'new-session':
            folder = command[command.index('-c') + 1]
            self.panes[PANE] = dict(agent(PANE, '', 'Shell', kind='shell', cwd=folder), writable=False)
            output = PANE + '\n'
        elif kind == 'set-option':
            self.panes[PANE]['friday_think'] = command[command.index('@tether_role') + 1] == 'friday-think'
            output = ''
        elif kind == 'display-message' and command[-1] == drafts.helper_close.CLOSE_FORMAT:
            if PANE not in self.panes:
                return CompletedProcess(argv, 1, '', 'Gone')
            output = '\t'.join(self.stamp) + '\n'
        elif kind == 'kill-pane':
            self.kills.append(command[-1])
            del self.panes[PANE]
            output = ''
        else:
            self.fail(f'Unexpected tmux call {command}')
        return CompletedProcess(argv, 0, output, '')

    def launch_agent(self, entry, kind, run, *, arguments):
        self.assertEqual((kind, run, arguments[-2:]), ('claude', self.run, ('--session-id', THREAD)))
        pane = entry['id']
        self.panes[pane] = dict(agent(pane, THREAD, 'Think Office', cwd=entry['cwd']), friday_think=entry['friday_think'])

    def advance(self, seconds):
        self.now += seconds
        self.elapsed += seconds

    def start(self, *args, **kwargs):
        return think.start(*(args or ('Office', 'What do we need?')), runtime=self.runtime, **kwargs)

    def ready(self):
        result = self.start()
        self.jobs.pop(0)()
        return result['id']

    def say(self, ident='T1', pane=PANE, thread=THREAD, text='  Keep this wording.\nAll of it.  ', **kwargs):
        return think.say(ident, pane, thread, text, runtime=self.runtime, **kwargs)

    def saved(self, ident='T1'):
        return think._find(think._load(self.folder, self.now, strict=True)['chats'], ident)

    def change(self, **values):
        data = think._load(self.folder, self.now, strict=True)
        data['chats'][0].update(values)
        think._save(self.folder, data)

    def assert_refused(self, status, message, call, *args, **kwargs):
        with self.assertRaisesRegex(notes.NotesError, message) as error:
            call(*args, **kwargs)
        self.assertEqual(error.exception.status, status)

    def test_profile_scratch_context_and_first_turn(self):
        self.panes['%42'] = agent('%42', TARGET, 'Docs Site', cwd='/srv/user/Docs Site')
        words = 'Keep my words.\nEven this spacing. '
        result = self.start('  An 🪴 office  layout ' + 'x' * 50, words, chat=' docs  SITE ',
                            chat_pane='%42', chat_thread=TARGET)
        chat = self.saved()
        path = paths.friday_think() / 'T1'
        self.assertEqual(result, dict(id='T1', state='starting', chat=('Think An office layout ' + 'x' * 50)[:40]))
        self.assertEqual((chat['context'], chat['folder'], path.stat().st_mode & 0o777),
                         ('Docs Site', str(path), 0o700))
        self.launch.assert_not_called()
        self.send.assert_not_called()
        self.jobs.pop(0)()
        arguments = self.launch.call_args.kwargs['arguments'][:-2]
        self.assertEqual(arguments, think.THINK_ARGS)
        # The launch types this at a shell prompt, so it must be one line (a live start failed on newlines).
        self.assertNotRegex(shlex.join(arguments), r'[\x00-\x1f\x7f]')
        self.assertEqual(arguments[:6], ('--model', drafts.OPUS, '--permission-mode', 'auto', '--setting-sources', 'user'))
        self.assertNotIn('--add-dir', arguments)
        self.assertEqual(arguments[arguments.index('--disallowedTools') + 1], 'AskUserQuestion,EnterPlanMode,ExitPlanMode')
        self.send.assert_called_once_with(self.panes[PANE], words + "\n\nContext: Mak's chat Docs Site works in "
                                          '/srv/user/Docs Site. You may read files there; do not edit them.')
        self.reply_reader.assert_called_once_with(*self.send.call_args.args)
        self.assertEqual(self.saved()['turns'][0], dict(n=1, said=words, skill=None, at=NOW, reply=REPLY,
                         short=SPOKEN, short_cut=False, replied_at=NOW))
        listing = think.listing(self.now)
        self.assertEqual(listing['open'], 'T1')
        self.assertNotIn('stamp', listing['chats'][0]['chat'])
        self.assertEqual(think.latest(self.now), dict(id='T1', title=chat['title'], state='ready', pane=PANE,
                                                    thread=THREAD, n=1, short=SPOKEN, length=len(REPLY)))

    def test_scratch_root_is_never_a_project_bundle(self):
        with patch.dict(os.environ, {'TETHER_FRIDAY_THINK': str(projects.root() / 'other-think')}):
            self.assertEqual(paths.friday_think(), projects.root() / 'other-think')
            self.start()
        self.assertTrue((projects.root() / 'other-think' / 'T1').is_dir())
        shown = '$1\tfriday-think\t%12\t\n$2\ta1b2c3d4e5f6\t%42\t\n'
        self.assertEqual(list(projects.marks(Mock(return_value=CompletedProcess([], 0, shown, '')))), ['$2'])
        with self.assertRaises(projects.ProjectError):
            projects.bundle('friday-think')

    def test_untrusted_folder_and_trust_dialog_refuse_without_answering_it(self):
        self.trust(self.root / 'another')
        self.assert_refused(400, 'Claude does not trust', self.start)
        self.run.assert_not_called()
        self.trust(projects.root())
        self.start()
        self.capture.return_value = (f"Accessing workspace:\n{self.saved()['folder']}\n"
                                     'Is this a project you created or one you trust?\n❯ Yes, I trust this folder')
        self.jobs.pop(0)()
        self.assertEqual(self.saved()['state'], 'failed')
        self.assertIn('Claude does not trust', self.saved()['error'])
        self.assertEqual(self.kills, [PANE])
        self.send.assert_not_called()

    def test_one_open_chat_turn_order_and_asked_then_close(self):
        started = self.start()
        self.assert_refused(409, 'A thinking chat about Office is open. Say pick it up, or close it first.', self.start)
        self.jobs.pop(0)()
        self.assertEqual(self.say(), dict(id=started['id'], n=2, state='thinking'))
        self.assert_refused(409, think.BUSY, self.say)
        self.assert_refused(409, 'A thinking chat about Office is open. Say pick it up, or close it first.', self.start)
        self.assertEqual(think.mark_asked('T1', NOW, self.now), {'ask_close': True})
        self.assertEqual(think.mark_asked('T1', NOW, self.now), {'ask_close': False})
        self.jobs.pop(0)()
        self.assertEqual(self.send.call_args.args[1], '  Keep this wording.\nAll of it.  ')
        self.assertEqual(think.read_reply('T1', 'all', self.now), {'id': 'T1', 'n': 2, 'text': REPLY})
        self.assertEqual(think.read_reply('T1', 'short', self.now), {'id': 'T1', 'n': 2, 'text': SPOKEN})
        for _ in range(2):
            self.assertEqual(think.close('T1', PANE, THREAD, runtime=self.runtime), {'state': 'closed'})
        self.assertEqual(self.saved()['closed_at'], self.now)
        self.assertEqual(self.kills, [PANE])
        self.assertEqual(self.start()['id'], 'T2')

    def test_say_refuses_changed_ids_threads_roles_and_stamp(self):
        self.ready()
        self.send.reset_mock()
        for args in (('T2', PANE, THREAD), ('T1', '%99', THREAD), ('T1', PANE, REUSED)):
            self.assert_refused(409, think.GONE, self.say, *args)
            self.assertEqual(self.saved()['state'], 'ready')
        for change in ('role', 'stamp'):
            with self.subTest(change=change):
                if change == 'role':
                    self.panes[PANE]['friday_think'] = False
                else:
                    self.stamp[0] = 'reused stamp'
                self.assert_refused(409, think.GONE, self.say)
                self.assertEqual(self.saved()['state'], 'failed')
                self.change(state='ready', error=None)
                self.panes[PANE]['friday_think'] = True
        self.assertFalse(self.jobs)
        self.send.assert_not_called()
        think.close('T1', PANE, THREAD, runtime=self.runtime)
        self.assertEqual(self.kills, [])

    def test_say_after_close_is_refused_and_sends_nothing(self):
        self.ready()
        self.send.reset_mock()
        turns = self.saved()['turns']
        think.close('T1', PANE, THREAD, runtime=self.runtime)
        self.assert_refused(409, think.GONE, self.say)
        self.assertEqual(self.saved()['state'], 'closed')
        self.assertEqual(self.saved()['turns'], turns)
        self.assertFalse(self.jobs)
        self.send.assert_not_called()

    def test_close_between_say_and_job_does_not_send_or_overwrite_archive(self):
        self.ready()
        self.send.reset_mock()
        self.say()
        think.close('T1', PANE, THREAD, runtime=self.runtime)
        self.jobs.pop(0)()
        self.send.assert_not_called()
        self.assertEqual(self.saved()['state'], 'closed')

    def test_close_during_launch_uses_creation_stamp_and_stops_the_job(self):
        self.start()
        self.assertEqual(self.request('POST', '/close', dict(id='T1', pane='', thread='')),
                         (409, {'error': think.GONE}))
        think.close('T1', PANE, '', runtime=self.runtime)
        self.jobs.pop(0)()
        self.launch.assert_not_called()
        self.send.assert_not_called()
        self.assertEqual(self.kills, [PANE])
        self.assertEqual(self.saved()['state'], 'closed')

    def test_close_during_launch_accepts_thread_saved_after_request(self):
        self.start()
        identity = self.saved()['chat']
        self.assertEqual(identity['thread'], '')
        request = dict(id='T1', pane=PANE, thread='')
        launch = drafts._launch

        def close_after_thread_save(*args, save_thread, **kwargs):
            def saved(thread):
                self.assertTrue(save_thread(thread))
                self.assertEqual(self.saved()['chat']['thread'], THREAD)
                for invalid in ('role', 'stamp'):
                    with self.subTest(invalid=invalid):
                        if invalid == 'role':
                            self.panes[PANE]['friday_think'] = False
                        else:
                            self.stamp[0] = 'reused stamp'
                        self.assertEqual(self.request('POST', '/close', request), (409, {'error': think.GONE}))
                        self.assertEqual(self.saved()['state'], 'starting')
                        self.assertEqual(self.kills, [])
                        self.panes[PANE]['friday_think'] = True
                        self.stamp[:] = STAMP
                self.assertEqual(self.request('POST', '/close', request), (200, {'state': 'closed'}))
                self.assertEqual(self.saved()['state'], 'closed')
                return True

            return launch(*args, save_thread=saved, **kwargs)

        with patch.object(drafts, '_launch', side_effect=close_after_thread_save):
            self.jobs.pop(0)()
        self.assertEqual(self.saved()['state'], 'closed')
        self.assertEqual(self.kills, [PANE])
        self.send.assert_not_called()

    def test_latest_can_find_the_last_chat_for_speech_after_close(self):
        first = self.ready()
        think.close(first, PANE, THREAD, runtime=self.runtime)
        self.assertIsNone(think.latest(self.now))
        self.assertEqual(think.latest(self.now, include_last=True)['state'], 'closed')
        self.advance(1)
        second = self.start('New topic', 'Plan the next step.')['id']
        self.assertEqual(think.latest(self.now, include_last=True)['id'], second)
        self.assertEqual(think.latest(self.now, chat_id=first, include_last=True)['id'], first)

    def test_close_question_requires_the_exact_last_sentence(self):
        question = think.THINK_CLOSE_QUESTION
        for reply in (question, f'Sure. {question}', f'All set!\n{question}'):
            with self.subTest(reply=reply):
                self.assertTrue(think.is_close_question(reply))
        for reply in (f'Sure, {question}', f'{question} Let me know.', f'Sure. "{question}"'):
            with self.subTest(reply=reply):
                self.assertFalse(think.is_close_question(reply))

    def test_close_saves_a_starting_record_with_no_pane_before_its_job_runs(self):
        with patch.object(drafts, '_make_pane'):
            self.start()
        self.assertIsNone(self.saved()['chat'])
        self.assertEqual(self.request('POST', '/close', {'id': 'T1'}), (400, {
            'error': 'Use a pane and conversation id.'}))
        self.assertEqual(self.request('POST', '/close', dict(id='T1', pane='', thread='')),
                         (200, {'state': 'closed'}))
        self.assertEqual(self.saved()['state'], 'closed')
        self.jobs.pop(0)()
        self.assertIsNone(self.saved()['chat'])
        self.assertEqual(self.saved()['state'], 'closed')
        self.launch.assert_not_called()
        self.send.assert_not_called()
        self.assertEqual(self.kills, [])

    def check_close_requires_a_live_thread(self, *, swept):
        for case in ('bound', 'shell', 'different thread', 'missing registry', 'unreadable'):
            with self.subTest(case=case):
                self.panes.clear()
                self.kills.clear()
                ident = self.ready()
                entry = self.panes[PANE]
                entries = self.runtime.entries
                if case == 'shell':
                    entry.update(agent='shell', registry=None, thread=None)
                elif case == 'different thread':
                    entry['thread'] = REUSED
                elif case == 'missing registry':
                    entry['registry'] = None
                elif case == 'unreadable':
                    entries = Mock(side_effect=PermissionError('Cannot read sessions'))
                runtime = replace(self.runtime, entries=entries)
                if swept:
                    self.advance(drafts.CLOSE_AGE + 1)
                    think.sweep(runtime=runtime)
                else:
                    with patch.object(server, 'friday_draft_runtime', return_value=runtime):
                        self.assertEqual(self.request('POST', '/close', dict(id=ident, pane=PANE, thread=THREAD)),
                                         (200, {'state': 'closed'}))
                chat = self.saved(ident)
                self.assertEqual(chat['state'], 'closed')
                self.assertEqual(chat['turns'][0]['reply'], REPLY)
                self.assertEqual(self.kills, [PANE] if case == 'bound' else [])
                self.assertEqual(chat['error'], None if case == 'bound' else think.UNVERIFIED_CLOSE)

    def test_manual_close_archives_even_if_it_cannot_kill_the_pane(self):
        self.check_close_requires_a_live_thread(swept=False)

    def test_sweep_archives_even_if_it_cannot_kill_the_pane(self):
        self.check_close_requires_a_live_thread(swept=True)

    def test_late_reply_after_pane_reuse_does_not_bind(self):
        self.ready()
        self.say()
        self.panes[PANE]['thread'] = REUSED
        self.jobs.pop(0)()
        self.assertEqual((self.saved()['state'], self.saved()['error']), ('failed', think.GONE))
        self.assertEqual(self.send.call_count, 1)
        think.close('T1', PANE, THREAD, runtime=self.runtime)
        self.assertEqual(self.kills, [])

    def test_timeout_keeps_chat_open_and_a_later_turn_can_reply(self):
        self.read.return_value = None
        self.start()
        self.jobs.pop(0)()
        chat = self.saved()
        self.assertEqual((self.elapsed, chat['state'], chat['error']), (600, 'ready', think.NO_REPLY))
        self.assertIsNone(chat['turns'][0]['reply'])
        self.assertEqual(self.kills, [])
        self.read.return_value = REPLY
        self.say()
        self.jobs.pop(0)()
        self.assertEqual(self.saved()['turns'][1]['short'], SPOKEN)

    def test_prefix_and_skill_checks_apply_to_both_first_and_later_turns(self):
        for first in ('', 'x' * 4001, '  /model', '! tool', '# title', ' @who', '? help', '$ echo', 'a\0b'):
            self.assert_refused(400, '.', self.start, 'Office', first)
        for skill in (True, [], '/debug', '/grilling'):
            self.assert_refused(400, 'installed planning skill', self.start, skill=skill)
        skill_file = paths.HOME / '.claude/skills/grilling/SKILL.md'
        skill_file.parent.mkdir(parents=True)
        skill_file.touch()
        self.start(skill='/grilling')
        self.jobs.pop(0)()
        self.assertEqual(self.send.call_args.args[1], '/grilling What do we need?')
        self.assert_refused(400, 'command character', self.say, text='\n#no')
        self.assert_refused(400, 'planning skill', self.say, skill='/grill-me')
        self.say(skill='/grilling')
        self.jobs.pop(0)()
        self.assertEqual(self.send.call_args.args[1], '/grilling   Keep this wording.\nAll of it.  ')

    def test_short_parse_fallback_and_reply_limits(self):
        self.assertEqual(think._short(REPLY), (SPOKEN, False))
        self.assertEqual(think._short('Prose.\n~~~tether-speak\nUse daylight.\n~~~~'), ('Use daylight.', False))
        self.assertEqual(think._short('First sentence. Second?\n```python\nNever read.\n```'), ('First sentence. Second?', True))
        self.assertEqual(think._short('Real prose.\n````md\n```tether-speak\nNested sample.\n```\n````'), ('Real prose.', True))
        self.assertEqual(think._short('Prose.\n```tether-speak\n \n```'), ('Prose.', True))
        self.assertEqual(think._short('word ' * 60), (' '.join(['word'] * 40), True))
        self.assertEqual(think._short('First sentence.\n' + '`' * 60000), ('First sentence.', True))
        self.assertEqual(think._short('```tether-speak\n' + 'x' * 401 + '\n```'), ('x' * 400, True))
        self.read.return_value = 'x' * 60001 + '\n' + REPLY
        self.ready()
        turn = self.saved()['turns'][0]
        self.assertEqual((len(turn['reply']), turn['short']), (60000, SPOKEN))

    def test_title_and_turn_limits(self):
        self.assert_refused(400, '1 to 80', self.start, 'x' * 81, 'Check.')
        self.start('x' * 80, 'y' * 4000)
        self.jobs.pop(0)()
        self.change(turns=[think._turn(n, 'Keep it.', None, self.now) for n in range(1, 200)])
        self.assertEqual(self.say()['n'], 200)
        self.jobs.pop(0)()
        self.assert_refused(409, 'already has 200', self.say)
        self.assertEqual(len(self.saved()['turns']), 200)

    def test_invalid_records_stay_byte_for_byte_and_bad_json_is_not_replaced(self):
        self.folder.mkdir(parents=True)
        bad = '{"id":"T7",  "title":"\\u2615","state":"made up"}'
        self.file.write_text('{"version":1,"next":1,"chats":[' + bad + ']}')
        self.assertEqual(think.listing(self.now), {'open': None, 'chats': []})
        self.assertEqual(self.start()['id'], 'T8')
        self.assertIn(bad, self.file.read_text())
        self.assertTrue((self.folder / '.think.lock').exists())
        self.assertFalse((self.folder / '.lock').exists())
        self.file.write_text('{"version": 1, "chats": [')
        self.assert_refused(503, think.STORE_ERROR, self.start)
        self.assertEqual(self.file.read_text(), '{"version": 1, "chats": [')

    def test_stale_starting_and_thinking_read_as_failed_at_the_same_bound(self):
        self.start()
        for state in ('starting', 'thinking'):
            self.change(state=state)
            self.assertEqual(think.listing(NOW + think.STALE)['chats'][0]['state'], state)
            listing = think.listing(NOW + think.STALE + 1)
            self.assertIsNone(listing['open'])
            self.assertEqual((listing['chats'][0]['state'], listing['chats'][0]['error']), ('failed', think.STOPPED))

    def test_sweep_archives_at_seven_days_then_only_keeps_recent_twenty(self):
        self.ready()
        self.advance(drafts.CLOSE_AGE)
        think.sweep(runtime=self.runtime)
        self.assertEqual(self.kills, [])
        self.advance(1)
        think.sweep(runtime=self.runtime)
        self.assertEqual((self.kills, self.saved()['state']), ([PANE], 'closed'))
        data = think._load(self.folder, self.now, strict=True)
        base = self.saved()
        data['chats'].extend(dict(base, id=f'T{n}', closed_at=self.now - n) for n in range(2, 25))
        data['chats'].append(dict(base, id='T25', closed_at=self.now - think.ARCHIVE_AGE - 1))
        think._save(self.folder, data)
        self.assertEqual(len(think.listing(self.now)['chats']), 20)
        think.sweep(runtime=self.runtime)
        self.assertEqual({chat['id'] for chat in think._load(self.folder, self.now)['chats']},
                         {f'T{n}' for n in range(1, 21)})
        self.advance(think.ARCHIVE_AGE + 1)
        think.sweep(runtime=self.runtime)
        self.assertEqual(think.listing(self.now), {'open': None, 'chats': []})

    def test_periodic_sweeps_close_at_seven_days_without_get_and_stop_on_exit(self):
        self.ready()
        self.advance(drafts.CLOSE_AGE - 1)
        for extra, state in ((0, 'ready'), (2, 'closed')):
            with self.subTest(state=state):
                self.now += extra
                swept = threading.Event()
                workers = []
                schedule = think.schedule_sweep

                def thinking_sweep(**kwargs):
                    workers.append(threading.current_thread())
                    schedule(**kwargs)
                    swept.set()

                with patch.object(think, 'schedule_sweep', side_effect=thinking_sweep), patch.object(
                        drafts, 'schedule_sweep') as draft_sweep, server.friday_sweeps():
                    self.assertTrue(swept.wait(5))
                    self.assertEqual(self.saved()['state'], state)
                    draft_sweep.assert_called_once()
                self.assertFalse(workers[0].is_alive())
                self.elapsed += drafts.SWEEP_INTERVAL
        self.assertEqual(self.kills, [PANE])

    def test_close_question_keeps_identity_across_same_title_replacement(self):
        text = f'Your thinking chat about Office is still open. {think.THINK_CLOSE_QUESTION}'
        self.ready()
        self.assertEqual(think.mark_asked('T1', NOW, self.now), {'ask_close': True})
        self.assertNotIn('close_question', think.listing(self.now)['chats'][0])
        question = think.close_question_target(text, NOW, self.now)
        self.assertEqual(question, ('T1', PANE, THREAD))
        close_args = dict(zip(('id', 'pane', 'thread'), question))
        self.assertEqual(self.request('POST', '/close', close_args), (200, {'state': 'closed'}))
        self.assertEqual(self.saved('T1')['state'], 'closed')
        self.advance(1)
        self.assertEqual(self.ready(), 'T2')
        self.assertEqual(think.close_question_target(text, NOW, self.now), ('T1', PANE, THREAD))
        self.assertEqual(self.request('POST', '/close', dict(id='T1', pane=PANE, thread=THREAD)),
                         (409, {'error': think.GONE}))
        self.assertEqual(self.saved('T2')['state'], 'ready')
        self.assertEqual(think.mark_asked('T2', NOW, self.now), {'ask_close': True})
        self.assertIsNone(think.close_question_target(text, NOW, self.now))
        self.assertEqual(think.mark_asked('T2', NOW + 1, self.now), {'ask_close': True})
        self.assertEqual(think.close_question_target(text, NOW + 1, self.now), ('T2', PANE, THREAD))

    def test_model_close_question_delivery_cannot_attach_to_replacement(self):
        self.ready()
        target = ('T1', PANE, THREAD)
        self.assertEqual(think.deliver_close_question(NOW, target, own_question=True, now=self.now), target)
        self.assertTrue(self.saved()['asked_close'])
        self.request('POST', '/close', dict(id='T1', pane=PANE, thread=THREAD))
        self.advance(1)
        self.assertEqual(self.ready(), 'T2')
        for binding in (target, None, ('T2', PANE, 'other-thread')):
            with self.subTest(binding=binding):
                self.assertIsNone(think.deliver_close_question(NOW, binding, own_question=True, now=self.now))
                self.assertFalse(self.saved('T2')['asked_close'])

    def test_failed_thinking_sweep_leaves_periodic_thread_running(self):
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = lambda interval: self.advance(interval) if stop.wait.call_count == 1 else True
        with patch.object(think, 'sweep', side_effect=[RuntimeError('bad sweep'), None]) as sweep, \
                patch.object(drafts, 'schedule_sweep') as draft_sweep, self.assertLogs(level='ERROR') as log:
            worker = threading.Thread(target=server._run_friday_sweeps, args=(stop,))
            worker.start()
            worker.join(5)
            self.assertFalse(worker.is_alive())
        self.assertEqual(sweep.call_count, 2)
        self.assertEqual(draft_sweep.call_count, 2)
        self.assertIn('RuntimeError: bad sweep', log.output[0])

    def test_asked_posts_are_deduplicated_per_call_until_speech_is_delivered(self):
        self.ready()
        text = f'Your thinking chat about Office is still open. {think.THINK_CLOSE_QUESTION}'
        target = ('T1', PANE, THREAD)

        def ask():
            status, result = self.request('POST', '/asked', {'id': 'T1'})
            self.assertEqual(status, 200)
            return result['ask_close']

        self.assertTrue(ask())
        self.assertFalse(ask())
        self.assertFalse(self.saved()['asked_close'])

        self.advance(1)
        self.call_started.return_value = None
        self.assertFalse(ask())
        self.call_started.return_value = self.now
        self.assertTrue(ask())
        self.assertIsNone(think.deliver_close_question(NOW, target, now=self.now))
        self.assertFalse(self.saved()['asked_close'])
        self.assertEqual(think.close_question_target(text, self.now, self.now), target)
        self.assertEqual(think.deliver_close_question(self.now, target, now=self.now), target)
        self.assertTrue(self.saved()['asked_close'])

        self.advance(1)
        self.call_started.return_value = self.now
        self.assertFalse(ask())

    def test_post_and_get_guards_and_sweep_throttle(self):
        for headers, code in ((dict(cookie=False), 401), (dict(origin='https://other.test'), 403),
                              (dict(write=False), 403)):
            for action in think.ACTIONS:
                self.assertEqual(self.request('POST', '/' + action, {}, **headers)[0], code)
        for action, data in (('close', {'id': 'T1', 'pane': PANE, 'thread': False}), ('asked', {'id': 'T-1'})):
            self.assertEqual(self.request('POST', '/' + action, data)[0], 400)
        self.assertEqual(self.request('GET', '', cookie=False)[0], 401)
        self.assertEqual(self.request('GET', ''), (200, {'open': None, 'chats': []}))
        self.assertEqual(self.request('GET', '')[0], 200)
        self.assertEqual(len(self.jobs), 1)
        self.advance(drafts.SWEEP_INTERVAL)
        self.assertEqual(self.request('GET', '')[0], 200)
        self.assertEqual(len(self.jobs), 2)
        self.run.assert_not_called()

    def request(self, method, suffix, data=None, *, cookie=True, origin='https://phone.test',
                write=True, peer='127.0.0.1', headers=None):
        handler = object.__new__(server.Handler)
        handler.client_address = (peer, 1)
        handler.log_request = Mock()
        body = json.dumps(data).encode() if data is not None else b''
        lines = [f'{method} {think.PREFIX}{suffix} HTTP/1.1', 'Host: phone.test', f'Content-Length: {len(body)}']
        lines += [f'{key}: {value}' for key, value in (headers or {}).items()]
        with patch.object(server.auth, 'MODE', 'token'), patch.object(server.auth, 'token', return_value='test-cookie'):
            if cookie:
                lines.append(f'Cookie: {server.auth.COOKIE}={server.auth.session_value()}')
            if origin is not None:
                lines.append(f'Origin: {origin}')
            if write:
                lines.append('X-Codex-Mobile: 1')
            handler.rfile = BytesIO('\r\n'.join(lines + ['', '']).encode() + body)
            handler.wfile = BytesIO()
            handler.handle_one_request()
        head, payload = handler.wfile.getvalue().split(b'\r\n\r\n', 1)
        return int(head.split()[1]), json.loads(payload)

    def grant(self, *, token='test-friday', **kwargs):
        headers = kwargs.pop('headers', {})
        if token is not None:
            headers = {**headers, server.command_history.FRIDAY_HEADER: token}
        options = {'cookie': False, 'origin': None, 'write': False, **kwargs}
        with patch.object(server.command_history, 'friday_token', return_value='test-friday'):
            return self.request('GET', '/friday-grant?id=T1', headers=headers, **options)

    def test_grant_checks_token_loopback_headers_and_live_role(self):
        self.ready()
        for kwargs in ({'token': None}, {'token': 'wrong'}, {'peer': '192.0.2.7'}, {'cookie': True},
                       {'origin': 'https://phone.test'}, {'headers': {'Forwarded': ''}}):
            self.assertEqual(self.grant(**kwargs)[0], 403)
        result = dict(id='T1', state='ready', pane=PANE, thread=THREAD, role_ok=True)
        self.assertEqual(self.grant(), (200, result))
        self.panes[PANE]['friday_think'] = False
        self.assertEqual(self.grant(), (200, dict(result, role_ok=False)))

    def test_grant_approval_matches_only_the_verified_panes_current_request(self):
        self.ready()
        self.runtime.status.return_value = {'state': 'Approval', 'approval': {'id': 'a' * 64}}
        with patch.object(server.command_history, 'friday_token', return_value='test-friday'):
            for fingerprint, match in (('a' * 64, True), ('b' * 64, False)):
                code, result = self.request('GET', f'/friday-grant?id=T1&approval={fingerprint}',
                    cookie=False, origin=None, headers={server.command_history.FRIDAY_HEADER: 'test-friday'})
                self.assertEqual((code, result['approval_ok']), (200, match))
        self.assertEqual(self.send.call_count, 1)

    def test_http_lifecycle(self):
        start = dict(title='Office', first='  Keep the window.\nAdd a shelf.  ')
        self.assertEqual(self.request('POST', '/start', dict(start, ticket=self.mint('start', start)))[0], 200)
        self.jobs.pop(0)()
        self.assertEqual(self.saved()['turns'][0]['said'], start['first'])
        target = dict(id='T1', pane=PANE, thread=THREAD)
        say = dict(target, text='Add a lamp.')
        self.assertEqual(self.request('POST', '/say', dict(say, ticket=self.mint('say', say)))[0], 200)
        self.jobs.pop(0)()
        self.assertEqual(self.request('POST', '/asked', target), (200, {'ask_close': True}))
        self.assertEqual(self.request('POST', '/close', target), (200, {'state': 'closed'}))
        self.assertEqual(self.request('GET', '')[1]['open'], None)

    def ticket(self, action, fields, *, token='test-friday', **options):
        headers = {} if token is None else {server.command_history.FRIDAY_HEADER: token}
        options = {'cookie': False, 'origin': None, 'write': False, **options}
        with patch.object(server.command_history, 'friday_token', return_value='test-friday'):
            return self.request('POST', '/friday-ticket', dict(fields, action=action), headers=headers, **options)

    def mint(self, action, fields):
        status, body = self.ticket(action, fields)
        self.assertEqual(status, 200, body)
        return body['ticket']

    def context_start(self):
        self.panes['%42'] = agent('%42', TARGET, 'Docs Site', cwd='/srv/user/Docs Site')
        return dict(title='Office', first='Keep the window.', chat='Docs Site', chat_pane='%42', chat_thread=TARGET)

    def test_start_refuses_replaced_context_pane(self):
        fields = self.context_start()
        ticket = self.mint('start', fields)
        del self.panes['%42']
        self.panes['%43'] = agent('%43', TARGET, 'Docs Site', cwd='/another/folder')
        result = self.request('POST', '/start', dict(fields, ticket=ticket))
        self.assertEqual((result, self.run.call_count, self.jobs),
                         ((409, {'error': 'The named chat changed. Say it again.'}), 0, []))

    def test_start_refuses_replaced_context_conversation_in_the_same_pane(self):
        fields = self.context_start()
        ticket = self.mint('start', fields)
        self.panes['%42'] = agent('%42', REUSED, 'Docs Site', cwd='/another/folder')
        result = self.request('POST', '/start', dict(fields, ticket=ticket))
        self.assertEqual((result, self.run.call_count, self.jobs),
                         ((409, {'error': 'The named chat changed. Say it again.'}), 0, []))

    def test_start_uses_the_unchanged_context_folder(self):
        fields = self.context_start()
        ticket = self.mint('start', fields)
        self.assertEqual(self.request('POST', '/start', dict(fields, ticket=ticket))[0], 200)
        self.jobs.pop(0)()
        self.send.assert_called_once_with(self.panes[PANE], fields['first'] + "\n\nContext: Mak's chat Docs Site works in "
                                          '/srv/user/Docs Site. You may read files there; do not edit them.')

    def test_start_ticket_requires_both_context_fields_only_for_a_named_chat(self):
        fields = self.context_start()
        for missing in ('chat_pane', 'chat_thread', 'chat'):
            with self.subTest(missing=missing):
                incomplete = dict(fields)
                del incomplete[missing]
                self.assertEqual(self.ticket('start', incomplete)[0], 400)
        unnamed = dict(title=fields['title'], first=fields['first'])
        for key in ('chat_pane', 'chat_thread'):
            with self.subTest(extra=key):
                self.assertEqual(self.ticket('start', dict(unnamed, **{key: None}))[0], 400)

    def test_start_ticket_refuses_changed_context_fields(self):
        fields = self.context_start()
        for changed in (dict(chat_pane='%43'), dict(chat_thread=REUSED)):
            with self.subTest(changed=changed):
                approved = dict(fields, ticket=self.mint('start', fields))
                self.assert_ticket_refused('start', dict(approved, **changed))
        self.run.assert_not_called()

    def test_ticket_mint_requires_friday_and_valid_fields_and_chat_identity(self):
        self.ready()
        say = dict(id='T1', pane=PANE, thread=THREAD, text='Add a lamp.')
        for options in ({'token': None}, {'token': 'wrong'}, {'cookie': True},
                        {'origin': 'https://phone.test'}, {'peer': '192.0.2.7'}):
            with self.subTest(options=options):
                self.assertEqual(self.ticket('say', say, **options)[0], 403)
        for action, fields in (('start', dict(title=9, first='Idea.')),
                               ('start', dict(title='Office', first='/clear')),
                               ('say', dict(say, id='invalid')), ('say', dict(say, pane='12')),
                               ('say', dict(say, thread='')), ('say', dict(say, text='')),
                               ('say', dict(say, skill='/model'))):
            with self.subTest(action=action, fields=fields):
                self.assertEqual(self.ticket(action, fields)[0], 400)
        for fields in (dict(say, id='T2'), dict(say, pane='%99'), dict(say, thread='old')):
            self.assertEqual(self.ticket('say', fields), (409, {'error': think.GONE}))
        self.assertEqual(self.request('POST', '/close', say)[0], 200)
        self.assertEqual(self.ticket('say', say), (409, {'error': think.GONE}))
        self.assertEqual(self.send.call_count, 1)

    def assert_ticket_refused(self, action, body):
        self.assertEqual(self.request('POST', '/' + action, body),
                         (403, {'error': 'Friday did not approve this message.'}))

    def test_resolve_revokes_an_unused_ticket_and_requires_friday_auth(self):
        self.ready()
        fields = dict(id='T1', pane=PANE, thread=THREAD, text='Add a lamp.')
        approved = dict(id='T1', ticket=self.mint('say', fields))
        for options in ({'token': None}, {'token': 'wrong'}, {'cookie': True},
                        {'origin': 'https://phone.test'}, {'peer': '192.0.2.7'}):
            self.assertEqual(self.ticket('resolve', approved, **options)[0], 403)
        for ident in (None, 'invalid'):
            self.assertEqual(self.ticket('resolve', dict(approved, id=ident))[0], 400)
        self.assertEqual(self.ticket('resolve', approved), (200, {'outcome': 'revoked'}))
        self.assert_ticket_refused('say', dict(fields, **approved))
        self.assertEqual(self.ticket('resolve', approved), (200, {'outcome': 'revoked'}))

    def test_resolve_revokes_an_expired_unused_ticket(self):
        self.ready()
        fields = dict(id='T1', pane=PANE, thread=THREAD, text='Add a lamp.')
        approved = dict(id='T1', ticket=self.mint('say', fields))
        self.advance(think.TICKET_TTL + 1)
        self.assertEqual(self.ticket('resolve', approved), (200, {'outcome': 'revoked'}))
        self.assert_ticket_refused('say', dict(fields, **approved))

    def test_resolve_uses_the_saved_digest_after_expiry_and_restart(self):
        self.ready()
        fields = dict(id='T1', pane=PANE, thread=THREAD, text='Add a lamp.')
        approved = dict(id='T1', ticket=self.mint('say', fields))
        self.assertEqual(self.request('POST', '/say', dict(fields, **approved))[0], 200)
        accepted = (200, {'outcome': 'accepted', 'n': 2})
        self.assertEqual(self.ticket('resolve', approved), accepted)
        self.advance(think.TICKET_TTL + 1)
        self.assertEqual(self.ticket('resolve', approved), accepted)

        digest = hashlib.sha256(approved['ticket'].encode()).hexdigest()
        self.assertEqual(self.saved()['turns'][1]['ticket'], digest)
        self.assertNotIn(approved['ticket'], self.file.read_text())
        status, listing = self.request('GET', '')
        self.assertEqual(status, 200)
        self.assertNotIn('ticket', listing['chats'][0]['turns'][1])

        unused = dict(id='T1', ticket=self.mint('say', fields))
        think._tickets.clear()
        think._ticket_outcomes.clear()
        self.assertEqual(self.ticket('resolve', approved), accepted)
        self.assertEqual(self.ticket('resolve', unused), (200, {'outcome': 'revoked'}))
        self.assertEqual(self.ticket('resolve', dict(approved, id='T2')), (200, {'outcome': 'revoked'}))
        self.assertEqual(self.request('POST', '/close', fields)[0], 200)
        self.assertEqual(self.ticket('resolve', approved), accepted)

    def test_resolve_reports_pending_even_after_expiry_until_say_finishes(self):
        self.ready()
        fields = dict(id='T1', pane=PANE, thread=THREAD, text='Add a lamp.')
        approved = dict(id='T1', ticket=self.mint('say', fields))

        def say(*args, **kwargs):
            self.advance(think.TICKET_TTL + 1)
            self.assertEqual(self.ticket('resolve', approved), (200, {'outcome': 'pending'}))
            self.assert_ticket_refused('say', dict(fields, **approved))
            raise OSError('Could not say the words.')

        with patch.object(think, 'say', side_effect=say):
            self.assertEqual(self.request('POST', '/say', dict(fields, **approved))[0], 503)
        self.assertEqual(self.ticket('resolve', approved), (200, {'outcome': 'revoked'}))

    def test_start_ticket_binds_all_fields_and_is_single_use_with_expiry(self):
        fields = dict(title='Office', first='Keep the window.')
        self.assert_ticket_refused('start', fields)
        self.assert_ticket_refused('start', dict(fields, ticket='unknown'))
        expired = self.mint('start', fields)
        self.advance(120)
        self.assert_ticket_refused('start', dict(fields, ticket=expired))
        for changed in (dict(title='Review'), dict(first='Add a lamp.'), dict(chat='Docs'),
                        dict(skill='/grilling')):
            with self.subTest(changed=changed):
                approved = dict(fields, ticket=self.mint('start', fields))
                self.assert_ticket_refused('start', dict(approved, **changed))
                self.assert_ticket_refused('start', approved)
        self.run.assert_not_called()
        self.send.assert_not_called()
        self.assertEqual(self.jobs, [])
        # A wall-clock step back does not extend a ticket: expiry uses the monotonic clock.
        rolled = dict(fields, ticket=self.mint('start', fields))
        self.elapsed += 121
        self.now -= 121
        self.assert_ticket_refused('start', rolled)
        self.now += 121
        approved = dict(fields, ticket=self.mint('start', fields))
        self.advance(119)
        self.assertEqual(self.request('POST', '/start', approved)[0], 200)
        self.assert_ticket_refused('start', approved)
        self.assertEqual(len(self.jobs), 1)
        blocked = dict(fields, ticket=self.mint('start', fields))
        self.assertEqual(self.request('POST', '/start', blocked)[0], 409)
        self.assert_ticket_refused('start', blocked)
        self.assertEqual(len(self.jobs), 1)

    def test_say_ticket_binds_all_fields_and_is_single_use_with_expiry(self):
        self.ready()
        fields = dict(id='T1', pane=PANE, thread=THREAD, text='Add a lamp.')
        self.assert_ticket_refused('say', fields)
        self.assert_ticket_refused('say', dict(fields, ticket='unknown'))
        expired = self.mint('say', fields)
        self.advance(120)
        self.assert_ticket_refused('say', dict(fields, ticket=expired))
        start = dict(title='Office', first='Keep the window.')
        wrong_action = self.mint('start', start)
        self.assert_ticket_refused('say', dict(fields, ticket=wrong_action))
        self.assert_ticket_refused('start', dict(start, ticket=wrong_action))
        for changed in (dict(id='T2'), dict(pane='%99'), dict(thread='old'), dict(text='Add a lamp. '),
                        dict(skill='/grilling')):
            with self.subTest(changed=changed):
                approved = dict(fields, ticket=self.mint('say', fields))
                self.assert_ticket_refused('say', dict(approved, **changed))
                self.assert_ticket_refused('say', approved)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.jobs, [])
        approved = dict(fields, ticket=self.mint('say', fields))
        self.assertEqual(self.request('POST', '/say', approved)[0], 200)
        self.jobs.pop(0)()
        self.assert_ticket_refused('say', approved)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.jobs, [])
        blocked = dict(fields, ticket=self.mint('say', fields))
        self.assertEqual(self.request('POST', '/close', fields)[0], 200)
        self.assertEqual(self.request('POST', '/say', blocked), (409, {'error': think.GONE}))
        self.assert_ticket_refused('say', blocked)
        self.assertEqual(self.send.call_count, 2)

    def test_discovered_role_blocks_restart_and_auto_resume(self):
        listed = "%12\t$3\tFriday chats\t0.0\t112\t/srv/user\t\tThink Office\t\t\t\t\tfriday-think\t0\n"
        run = Mock(return_value=CompletedProcess([], 0, listed, ''))
        with patch.object(drafts.agents.procinfo, 'table', return_value={112: (1, 'claude')}), \
                patch.object(drafts.agents, 'process_start', return_value='start'), \
                patch.object(drafts.agents, 'claude_registries', return_value=[
                    dict(pid=112, sessionId=THREAD, cwd='/srv/user', registry='/registry', tmux='fake.%12')]):
            row, = drafts.agents.discover({}, run, repair_zoom=False)
        self.assertTrue(row['friday_think'])
        self.assertFalse(server.auto_resume._eligible(row))
        self.assertTrue(server.auto_resume._eligible(dict(row, friday_think=False)))
        with self.assertRaises(restart_tab.Refused) as error:
            restart_tab.restart(dict(pane=PANE, thread=THREAD, session='Friday chats', project=''),
                                sessions=lambda: [row], forget_sessions=Mock(), run=self.run)
        self.assertEqual(error.exception.status, 409)
        self.run.assert_not_called()

    def test_reply_reader_matches_the_cli_skill_wrapper(self):
        path = self.root / 'transcript.jsonl'
        cases = (('/grilling', 'Inspect the options.'), ('/wayfinder', 'Outline steps.\n\nContext: A second line.'))
        for command, words in cases:
            with self.subTest(command=command):
                read = server.draft_reply_reader({'transcript': str(path)}, f'{command} {words} ')
                records = [
                    {'type': 'user', 'message': {'role': 'user', 'content':
                        f'<command-name>{command}</command-name>\n<command-args>{words}</command-args>'}},
                    {'type': 'user', 'isMeta': True, 'message': {'role': 'user', 'content': 'Skill body'}},
                    {'type': 'assistant', 'message': {'role': 'assistant', 'stop_reason': 'end_turn', 'content': REPLY}},
                    {'type': 'system', 'subtype': 'turn_duration'},
                ]
                with path.open('a') as stream:
                    stream.writelines(json.dumps(record) + '\n' for record in records)
                self.assertEqual(read(), REPLY)

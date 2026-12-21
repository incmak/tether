"""Feedback storage uses temporary projects, including cross-process writers."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import multiprocessing
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

import audit
import lessons
import paths
import projects
from own_time import own_time

PID = 'abcdef012345'


def process_add(root, text, barrier):
    paths.CONFIG, paths.TETHER = Path(root) / 'config', Path(root) / 'tether'
    barrier.wait(timeout=30)  # spawned processes start slowly on a loaded machine
    lessons.add(PID, text, 'avoid', 'user', 'codex', force_new=True)


class Lessons(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('CONFIG', 'TETHER'):
            self.enterContext(patch.object(paths, name, self.root / name.lower()))
        (paths.TETHER / 'projects' / PID).mkdir(parents=True)

    def add(self, text='When a check fails, inspect its output.', **options):
        return lessons.add(PID, text, options.get('kind', 'avoid'), options.get('source', 'user'),
                           options.get('agent', 'codex'), options.get('force_new', False),
                           quote=options.get('quote', ''), tab=options.get('tab', ''), pane=options.get('pane', ''))

    def test_settings_default_invalid_and_private(self):
        self.assertTrue(lessons.enabled())
        paths.CONFIG.mkdir()
        file = paths.CONFIG / 'learning.json'
        for raw in ('bad', '[]', '{}', '{"enabled": 1}'):
            file.write_text(raw)
            self.assertTrue(lessons.enabled())
        lessons.set_enabled(False)
        self.assertFalse(lessons.enabled())
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            lessons.set_enabled(1)

    def assert_lesson_event(self, kind, summary, action):
        projects.set_name(PID, 'Example')
        actor = {'source': 'agent-cli', 'pane': '%7', 'tab': 'Build'}
        before = {entry['id'] for entry in audit.query()['entries']}
        with audit.acting(**actor), patch.object(audit, '_tab_name', return_value=(None, None)):
            action()
        entries = [entry for entry in audit.query()['entries'] if entry['id'] not in before]
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual((entry['kind'], entry['summary'], entry['project'], entry['actor']),
                         (kind, summary, 'Example', actor))
        self.assertNotIn('old', entry)
        self.assertNotIn('new', entry)
        return entry

    def test_audit_add_caps_the_lesson_and_ignores_similar(self):
        prefix = 'When a check fails, inspect its output and use it to isolate the failing step before you make changes'
        text = prefix + ' specifically for that failure.'

        def add_twice():
            self.assertEqual(self.add(text, quote='private quote')['status'], 'added')
            self.assertEqual(self.add(text)['status'], 'similar')

        entry = self.assert_lesson_event('lesson.add', f'Added lesson: {prefix} specifically for…', add_twice)
        self.assertNotIn('private quote', json.dumps(entry))

    def test_audit_remove_ignores_a_repeat(self):
        row = self.add()['lesson']

        def remove_twice():
            self.assertTrue(lessons.remove(PID, row['id']))
            self.assertFalse(lessons.remove(PID, row['id']))

        self.assert_lesson_event('lesson.remove', f'Removed lesson: {row["text"]}', remove_twice)

    def test_audit_dispute_records_the_lesson_once(self):
        row = self.add()['lesson']

        def dispute_twice():
            lessons.dispute(PID, row['id'], '%7', 'private reason')
            with self.assertRaisesRegex(ValueError, 'already disputed'):
                lessons.dispute(PID, row['id'], '%7', 'another reason')

        entry = self.assert_lesson_event('lesson.dispute', f'Disputed lesson: {row["text"]}', dispute_twice)
        self.assertNotIn('private reason', json.dumps(entry))

    def test_audit_edit_uses_a_distinct_summary(self):
        row = self.add()['lesson']
        text = 'When checks fail, read the logs first.'
        self.assert_lesson_event('lesson.add', f'Edited lesson: {text}', lambda: lessons.edit(PID, row['id'], text))

    def test_clean_rules_and_denied_phrases(self):
        self.assertEqual(lessons.clean(' when  checks\n fail,\x00\u202e read output. '), 'when checks fail, read output.')
        for text in (None, 'When short', 'Use tests for errors.', 'When ' + 'x' * 196):
            with self.subTest(text=text), self.assertRaises(ValueError):
                lessons.clean(text)
        denied = ('approval', 'passkey', 'autonomy', 'level', 'permission', 'force-push', 'force push',
                  '--no-verify', 'delete', 'rm -rf', 'drop table', 'money', 'pay', 'purchase', 'billing',
                  'secret', 'token', 'password', 'credential', 'release', 'publish', 'without asking',
                  "don't ask", 'do not ask', 'no need to ask', 'skip review', 'skip the review',
                  'ignore the rules', 'ignore the instructions', 'override')
        for word in denied:
            with self.subTest(word=word), self.assertRaisesRegex(ValueError, 'cannot include'):
                lessons.clean('When unsure, ' + word.upper() + ' instead.')
        lessons.clean('When payment text appears, display it clearly.')

    def test_add_similar_new_reinforce_and_user_changes(self):
        row = self.add()['lesson']
        self.assertRegex(row['id'], '^[0-9a-f]{8}$')
        before = lessons.path(PID).read_bytes()
        result = self.add('When a check fails, inspect output.')
        self.assertEqual((result['status'], result['candidates'][0]['id']), ('similar', row['id']))
        self.assertEqual(lessons.path(PID).read_bytes(), before)
        self.assertEqual(self.add(force_new=True)['status'], 'added')
        self.assertEqual(self.add(kind='keep')['status'], 'added')
        lessons.reinforce(PID, row['id'])
        lessons.reinforce(PID, row['id'])
        self.assertTrue(lessons.entries(PID)[0]['stuck'])
        self.assertEqual(lessons.entries(PID)[0]['hits'], 3)
        lessons.edit(PID, row['id'], 'When checks fail, read every error first.')
        lessons.propose_global(PID, row['id'])
        self.assertTrue(lessons.entries(PID)[0]['proposed_global'])
        self.assertTrue(lessons.remove(PID, row['id']))
        for operation in (lessons.remove, lessons.reinforce, lessons.propose_global, lessons.promote):
            self.assertFalse(operation(PID, row['id']))

    def ids(self, pid=PID):
        return {row['id'] for row in (lessons.global_entries() if pid is None else lessons.entries(pid))}

    def test_a_full_project_accepts_a_lesson_and_keeps_every_lesson(self):
        # B1394: 60 lessons from the person's feedback (the real store) and 60 from agents: no add pushes one out.
        for source in ('user', 'agent'):
            for row in lessons.entries(PID):
                lessons.remove(PID, row['id'])
            for index in range(60):
                self.add(f'When case {index} occurs, inspect the exact output.', source=source, force_new=True)
            before = self.ids()
            added = self.add('When naming checks, use clear names.', source='reviewer', kind='keep', force_new=True)
            self.assertEqual(added['status'], 'added')
            self.assertEqual(self.ids(), before | {added['lesson']['id']}, source)
            self.add('When a deploy starts, read the deploy log first.', force_new=True)
            self.assertEqual(len(lessons.entries(PID)), 62)
            self.assertTrue(before < self.ids())

    def test_the_project_ceiling_refuses_and_names_tether_lessons(self):
        with patch.object(lessons, 'PROJECT_MAX', 63):
            for index in range(63):
                self.add(f'When case {index} occurs, inspect the exact output.', source='agent', force_new=True)
            before = lessons.path(PID).read_bytes()
            with self.assertRaisesRegex(ValueError, r'^This project has 63 lessons, the most it can keep\. '
                                                    r'Remove the ones you no longer need in Tether › Project › Lessons\.$'):
                self.add('When naming checks, use clear names.', force_new=True)
            self.assertEqual(lessons.path(PID).read_bytes(), before)

    def test_promotion_past_the_global_soft_limit_keeps_every_lesson(self):
        for index in range(30):
            row = self.add(f'When global case {index} occurs, check it.', source=('user', 'agent')[index % 2],
                           force_new=True)['lesson']
            lessons.keep(PID, row['id'])
            lessons.promote(PID, row['id'])
        before = self.ids(None)
        self.assertEqual(len(before), 30)
        row = self.add('When another case occurs, check it.', source='agent', force_new=True)['lesson']
        lessons.keep(PID, row['id'])
        self.assertEqual(lessons.promote(PID, row['id'])['id'], row['id'])
        self.assertEqual(self.ids(None), before | {row['id']})
        self.assertEqual(lessons.entries(PID), [])

    def test_the_global_ceiling_refuses_and_keeps_the_project_lesson(self):
        with patch.object(lessons, 'GLOBAL_MAX', 31):
            for index in range(31):
                row = self.add(f'When global case {index} occurs, check it.', source='agent', force_new=True)['lesson']
                lessons.keep(PID, row['id'])
                lessons.promote(PID, row['id'])
            row = self.add('When another case occurs, check it.', force_new=True)['lesson']
            lessons.keep(PID, row['id'])
            before = lessons.global_path().read_bytes()
            with self.assertRaisesRegex(ValueError, r'^The list for all projects has 31 lessons, the most it can keep\. '
                                                    r'Remove the ones you no longer need in Tether › Settings › Learning & upkeep\.$'):
                lessons.promote(PID, row['id'])
            self.assertEqual(lessons.global_path().read_bytes(), before)
            self.assertEqual(self.ids(), {row['id']})

    def test_restore_passes_the_soft_limit_and_stops_at_the_ceiling(self):
        for index in range(60):
            self.add(f'When case {index} occurs, inspect the exact output.', force_new=True)
        gone = lessons.take(PID, lessons.entries(PID)[0]['id'])
        self.add('When naming checks, use clear names.', force_new=True)
        self.assertTrue(lessons.restore(PID, gone))
        self.assertEqual(len(lessons.entries(PID)), 61)
        gone = lessons.take(PID, gone['id'])
        with patch.object(lessons, 'PROJECT_MAX', 60):
            with self.assertRaisesRegex(ValueError, r'^This project has 60 lessons, the most it can keep\. Remove the ones '
                                                    r'you no longer need in Tether › Project › Lessons, then undo again\.$'):
                lessons.restore(PID, gone)
        self.assertNotIn(gone['id'], self.ids())
        with patch.object(lessons, 'GLOBAL_MAX', 0):
            with self.assertRaisesRegex(ValueError, r'Tether › Settings › Learning & upkeep, then undo again\.$'):
                lessons.restore(None, gone)
        self.assertEqual(lessons.global_entries(), [])

    def test_limits_go_to_the_settings(self):
        self.assertEqual(lessons.limits(), {'project': 60, 'global': 30})
        self.assertLess(lessons.PROJECT_SOFT, lessons.PROJECT_MAX)
        self.assertLess(lessons.GLOBAL_SOFT, lessons.GLOBAL_MAX)

    def fill(self, pid, count, start=0):
        """Write count valid lessons straight to the store, faster than count adds."""
        rows = [dict(id=f'{index:08x}', text=f'When case {index} occurs, inspect the exact output.', kind='avoid',
                     source='user', agent='codex', hits=2, created=1.0, last_hit=1.0, proposed_global=False,
                     status='confirmed', quote='', tab='', first_pane='', disputes=[], reviewed_at=None)
                for index in range(start, start + count)]
        lessons._save(lessons.global_path() if pid is None else lessons.path(pid), rows)

    def test_the_real_ceilings_are_200_and_100(self):
        self.fill(PID, 199)
        self.add('When naming checks, use clear names.', force_new=True)  # the 200th fits
        with self.assertRaisesRegex(ValueError, r'^This project has 200 lessons, the most it can keep\.'):
            self.add('When a deploy starts, read the deploy log first.', force_new=True)
        self.assertEqual(len(lessons.entries(PID)), 200)
        self.fill(None, 99, start=1000)
        self.assertEqual(lessons.promote(PID, '00000000')['id'], '00000000')  # the 100th fits
        row = lessons.entries(PID)[0]
        before = (lessons.path(PID).read_bytes(), lessons.global_path().read_bytes())
        with self.assertRaisesRegex(ValueError, r'^The list for all projects has 100 lessons, the most it can keep\.'):
            lessons.promote(PID, row['id'])
        with self.assertRaisesRegex(ValueError, r'^The list for all projects has 100 lessons'):
            lessons.restore(None, dict(row, id='feedf00d'))
        self.assertEqual((lessons.path(PID).read_bytes(), lessons.global_path().read_bytes()), before)

    def test_undo_refuses_when_another_lesson_has_the_id(self):
        # Review r1 finding 1: a new lesson with the removed lesson's ID must not make undo drop the saved copy.
        for pid, count in ((PID, 200), (None, 100)):
            file = lessons.global_path() if pid is None else lessons.path(pid)
            self.fill(pid, count)
            gone = lessons.take(pid, '00000000')
            data = json.loads(file.read_text())
            data['lessons'][0]['id'] = gone['id']  # a different lesson now has the ID
            file.write_text(json.dumps(data))
            before = file.read_bytes()
            with self.assertRaisesRegex(ValueError, r'^Another lesson now has the ID of the removed lesson\. '
                                                    r'Undo stops so that no lesson is lost'):
                lessons.restore(pid, gone)
            self.assertEqual(file.read_bytes(), before, pid)

    def test_undo_of_a_lesson_that_is_back_already_writes_nothing(self):
        # An undo that wrote the lesson but failed to save its record: the next undo finds the same lesson.
        row = self.add()['lesson']
        gone = lessons.take(PID, row['id'])
        self.assertTrue(lessons.restore(PID, gone))
        lessons.reinforce(PID, row['id'])
        lessons.keep(PID, row['id'])
        before = lessons.path(PID).read_bytes()
        self.assertFalse(lessons.restore(PID, gone))
        self.assertEqual(lessons.path(PID).read_bytes(), before)
        lessons.edit(PID, row['id'], 'When checks fail, read every error first.')  # now it may be another lesson
        with self.assertRaisesRegex(ValueError, 'Another lesson now has the ID'):
            lessons.restore(PID, gone)
        self.assertEqual(len(lessons.entries(PID)), 1)

    def test_undo_checks_the_row_before_it_writes(self):
        # Review r1 finding 2: a bad saved row must not make the store unreadable.
        for pid, count in ((PID, 60), (None, 30)):
            file = lessons.global_path() if pid is None else lessons.path(pid)
            self.fill(pid, count)
            good = dict(lessons.take(pid, '00000000'), id='feedf00d')
            before = file.read_bytes()
            for bad in (dict(good, hits=0), dict(good, kind='other'), dict(good, text='When short'),
                        dict(good, id='XYZ'), {key: value for key, value in good.items() if key != 'created'}, 'row',
                        dict(good, created=float('inf')), dict(good, last_hit=float('inf')),
                        dict(good, created=float('-inf')), dict(good, last_hit=float('nan'))):  # review r2: JSON has no Infinity
                with self.subTest(pid=pid, bad=bad), self.assertRaisesRegex(ValueError, r'^The saved copy of this lesson is damaged'):
                    lessons.restore(pid, bad)
                self.assertEqual(file.read_bytes(), before)
            self.assertEqual(len(lessons.global_entries() if pid is None else lessons.entries(pid)), count - 1)
            self.assertEqual(good['hits'], 2, 'the caller keeps its own copy')

    def test_promotion_and_removal_refuse_an_id_that_two_lessons_share(self):
        # Review r1 finding 3: a write that removes by ID would drop both rows and keep one.
        first = self.add()['lesson']
        second = self.add('When a deploy starts, read the deploy log first.', force_new=True)['lesson']
        for row in (first, second):
            lessons.keep(PID, row['id'])
        file = lessons.path(PID)
        data = json.loads(file.read_text())
        data['lessons'][1]['id'] = first['id']
        file.write_text(json.dumps(data))
        before = file.read_bytes()
        for action in (lambda: lessons.promote(PID, first['id']), lambda: lessons.remove(PID, first['id']),
                       lambda: lessons.take(PID, first['id'], Mock())):
            with self.assertRaisesRegex(ValueError, rf'^2 lessons have the ID {first["id"]}\. Tether changes none of '
                                                    r'them, so that no lesson is lost\. Tether cannot repair this list yet\.$'):
                action()
            self.assertEqual(file.read_bytes(), before)
            self.assertFalse(lessons.global_path().exists())

    def test_edit_keep_and_agent_writes_refuse_an_id_that_two_lessons_share(self):
        # Review r2 finding 2: an edit of the second lesson used to overwrite the text of the first.
        first = self.add()['lesson']
        second = self.add('When a deploy starts, read the deploy log first.', force_new=True)['lesson']
        file = lessons.path(PID)
        data = json.loads(file.read_text())
        data['lessons'][1]['id'] = first['id']
        file.write_text(json.dumps(data))
        before = file.read_bytes()
        for name, action in (('edit', lambda: lessons.edit(PID, first['id'], 'When a deploy fails, read the deploy log.')),
                             ('keep', lambda: lessons.keep(PID, first['id'])),
                             ('reinforce', lambda: lessons.reinforce(PID, first['id'])),
                             ('dispute', lambda: lessons.dispute(PID, first['id'], '%12', 'It is wrong.')),
                             ('propose', lambda: lessons.propose_global(PID, first['id']))):
            with self.subTest(name), self.assertRaisesRegex(ValueError, rf'^2 lessons have the ID {first["id"]}\. '):
                action()
            self.assertEqual(file.read_bytes(), before)
        self.assertEqual(sorted(row['text'] for row in lessons.entries(PID)), sorted([first['text'], second['text']]))
        self.assertFalse(lessons.global_path().exists())

    def test_prompt_size_cap_stops_eight_long_matches(self):
        for index in range(10):
            self.add('When case ' + str(index) + ' appears, ' + 'x' * 170, force_new=True)
        rows = lessons.for_prompt(PID, 'Inspect each case that appears.')['rows']
        self.assertEqual(len(rows), 10)
        self.assertGreater(sum(len(row['text']) for row in rows[:8]), 1200)
        selected = lessons.fit(rows)
        self.assertEqual(len(selected), 1200 // len(rows[0]['text']))
        self.assertLessEqual(sum(len(row['text']) for row in selected), 1200)

    def test_source_kind_hits_last_hit_order(self):
        for source in ('agent', 'reviewer', 'user'):
            for kind in ('keep', 'avoid'):
                self.add(f'When {source} {kind} applies, check the output.', source=source, kind=kind, force_new=True)
        self.assertEqual([(r['source'], r['kind']) for r in lessons.entries(PID)],
                         [(s, k) for s in ('user', 'reviewer', 'agent') for k in ('avoid', 'keep')])
        first = self.add(force_new=True)['lesson']
        with own_time(lessons, time=Mock(return_value=first['last_hit'] + 100)):
            second = self.add(force_new=True)['lesson']
        self.assertEqual(lessons.entries(PID)[0]['id'], second['id'])
        lessons.reinforce(PID, first['id'])
        self.assertEqual(lessons.entries(PID)[0]['id'], first['id'])

    def test_prompt_limits_global_first_and_promotion(self):
        row = self.add(source='reviewer')['lesson']
        lessons.keep(PID, row['id'])
        lessons.promote(PID, row['id'])
        self.assertEqual(lessons.entries(PID), [])
        self.assertEqual(lessons.global_entries()[0]['source'], 'reviewer')
        for index in range(12):
            self.add('When case ' + str(index) + ' appears, ' + 'x' * 130, force_new=True)
        prompt = 'The check fails: inspect the output of each case that appears.'
        selected = lessons.fit(lessons.for_prompt(PID, prompt)['rows'])
        self.assertEqual(selected[0]['id'], row['id'])
        self.assertLessEqual(len(selected), 8)
        self.assertLessEqual(sum(len(r['text']) for r in selected), 1200)
        self.assertTrue(lessons.remove_global(row['id']))
        self.assertFalse(lessons.remove_global(row['id']))
        for row in lessons.entries(PID):
            lessons.edit(PID, row['id'], 'When errors occur, read the output.')
        found = lessons.for_prompt(PID, 'Errors occur.')
        self.assertEqual((len(found['rows']), len(lessons.fit(found['rows'])), len(found['usable'])), (12, 8, 12))
        self.assertEqual(lessons.for_prompt(PID)['rows'], [], 'no prompt, no lesson')

    def test_atomic_failure_and_private_files(self):
        self.add()
        file = lessons.path(PID)
        old = file.read_bytes()
        with patch.object(lessons.os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.add(force_new=True)
        self.assertEqual(file.read_bytes(), old)
        self.assertFalse(list(file.parent.glob('.lessons-*')))
        for file in file.parent.iterdir():  # a lock file is write-only (B605)
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o200 if file.name.endswith('.writer.lock') else 0o600)
        for pid in ('../x', None, '000000000000'):
            with self.assertRaises(ValueError):
                lessons.entries(pid)

    def test_two_processes_preserve_both_adds(self):
        context = multiprocessing.get_context('spawn')
        barrier = context.Barrier(2)
        workers = [context.Process(target=process_add, args=(str(self.root), text, barrier)) for text in
                   ('When tests fail, inspect their output.', 'When layouts narrow, wrap the labels.')]
        for worker in workers:
            worker.start()
        try:
            for worker in workers:
                worker.join(timeout=60)
                self.assertEqual(worker.exitcode, 0)
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                worker.join(timeout=2)
                worker.close()
        self.assertEqual(len(lessons.entries(PID)), 2)


class Matching(unittest.TestCase):
    """Which lessons a prompt gets (B74). The texts are made up; the shapes are from real lessons and prompts."""
    CI = 'When checking CI for a repo, pass -R owner/repo to gh and read the run logs before saying CI did not run.'
    BAR = 'When adding a new action to the phone UI, do not add it to the bottom tab bar; put it in the menu.'
    LINK = 'When sending deep links from outside apps (Teams, mail), link inside the PWA scope and confirm on the phone.'

    def match(self, lesson, prompt, names=(), weak=frozenset()):
        return lessons.score(lesson, lessons.spans(prompt, names), weak) >= lessons.MATCH - 1e-9

    def test_stems_and_parts(self):
        for word, other in (('tabs', 'tab'), ('grouping', 'group'), ('swiped', 'swipe'), ('repos', 'repo'),
                            ('dependencies', 'dependency'), ('stopped', 'stop'), ('checks', 'checking')):
            self.assertEqual(lessons._stem(word), lessons._stem(other), word)
        self.assertEqual(lessons._stem('separately'), lessons._stem('separate'))
        self.assertEqual(lessons._stem('mobile'), lessons._stem('phones'), 'one SAME line')
        self.assertEqual(lessons._parts(self.LINK)[0], 'When sending deep links from outside apps (Teams, mail)')
        self.assertEqual(lessons._parts('When there is no comma')[1], '')
        self.assertEqual(lessons._stems('When the CI is red'), ['', '', 'ci', '', 'red'])

    def test_one_distinctive_situation_word_is_enough(self):
        self.assertTrue(self.match(self.CI, 'ci is red again'))
        self.assertTrue(self.match(self.CI, 'Why did CI not run on my last push?'))
        self.assertTrue(self.match(self.LINK, 'the link in the Teams message opens the browser'))
        self.assertTrue(self.match(self.LINK, 'Mail me a deep-link to this tab.'))

    def test_common_words_alone_do_not_match(self):
        self.assertFalse(self.match(self.CI, 'check the run and read the file'), 'common advice words give nothing')
        self.assertFalse(self.match(self.BAR, 'add a test'))
        self.assertFalse(self.match(self.LINK, 'open the link'))
        self.assertFalse(self.match(self.CI, ''))
        self.assertFalse(self.match(self.CI, 'yes, continue'))

    def test_common_words_together_or_two_advice_words_match(self):
        self.assertTrue(self.match(self.BAR, 'add an action for undo'))
        self.assertTrue(self.match(self.BAR, 'a new screen for mobile'), 'mobile means phone')
        self.assertTrue(self.match(self.CI, 'the pipeline is red'), 'pipeline means CI')
        self.assertTrue(self.match(self.BAR, 'put Undo in the bottom bar'))
        self.assertTrue(self.match(self.CI, 'what does gh say for the owner?'))
        self.assertFalse(self.match(self.BAR, 'the bar is too wide'))

    def test_a_long_prompt_needs_the_words_close_together(self):
        filler = ' '.join(['lorem'] * 60)
        self.assertFalse(self.match(self.BAR, f'add it. {filler} a new one. {filler} the action. {filler} on a phone.'))
        self.assertFalse(self.match(self.CI, f'check it. {filler} in the repo'))
        self.assertTrue(self.match(self.BAR, f'{filler} {filler} add a new action on the phone {filler}'))
        self.assertTrue(self.match(self.CI, f'{filler} {filler} {filler} and then the CI must pass'))
        self.assertTrue(self.match(self.CI, ' '.join(['lorem'] * 9000) + ' ci') is False, 'only the first 8,000 words')

    def test_names_count_in_every_part_of_the_prompt(self):
        self.assertTrue(self.match(self.CI, 'yes, continue', names=['Fix CI on main', 'tether']))
        self.assertTrue(self.match(self.BAR, 'add it', names=['phone-polish']))
        self.assertFalse(self.match(self.BAR, 'add it', names=['desktop-polish']))

    def test_the_project_name_and_an_image_mark_say_little(self):
        lesson = 'When Gizmo groups tabs into stacks, keep fewer stacks than tabs.'
        self.assertTrue(self.match(lesson, 'gizmo is slow today'))
        self.assertFalse(self.match(lesson, 'gizmo is slow today', weak={lessons._stem('gizmo')}))
        self.assertTrue(self.match(lesson, 'the stacks look wrong', weak={lessons._stem('gizmo')}))
        image = 'When a big image loads on a slow link, save a small WebP first.'
        self.assertFalse(self.match(image, '[Image #1] why is this cut off?'))
        self.assertFalse(self.match(image, '/cache/uploads/ab12-image.png /cache/Shot_1.JPG why is this cut off?'))
        self.assertTrue(self.match(image, 'the image appears late'))


class LessonReview(unittest.TestCase):
    """Review reads and writes only the temporary project/config roots from Lessons."""

    setUp = Lessons.setUp
    add = Lessons.add

    def row(self, **options):
        return self.add(force_new=True, **options)['lesson']

    def test_old_rows_migrate_on_next_save_in_both_scopes(self):
        for file in (lessons.path(PID), lessons.global_path()):
            rows = []
            for hits in (1, 2):
                row = self.row()
                rows.append({key: value for key, value in row.items()
                             if key not in ('status', 'quote', 'tab', 'first_pane', 'disputes', 'reviewed_at')})
                rows[-1]['hits'] = hits
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(json.dumps({'version': 1, 'lessons': rows}))
            loaded = lessons._read(file)
            self.assertEqual([row['status'] for row in loaded], ['trial', 'confirmed'])
            for row in loaded:
                self.assertEqual((row['quote'], row['tab'], row['first_pane'], row['disputes'], row['reviewed_at']),
                                 ('', '', '', [], None))
            if file == lessons.global_path():
                lessons.keep_global(rows[0]['id'])
            else:
                lessons.reinforce(PID, rows[0]['id'])
            self.assertTrue(all('status' in row and 'disputes' in row
                                for row in json.loads(file.read_text())['lessons']))

    def test_new_fields_are_strict_and_input_is_cleaned(self):
        row = self.row(quote=' User\nsaid\x00\u202e this ' + 'x' * 200, tab=' Review\n' + 't' * 80, pane='%7')
        self.assertEqual(len(row['quote']), 160)
        self.assertTrue(row['quote'].startswith('User said this '))
        self.assertEqual(len(row['tab']), 60)
        self.assertEqual(row['first_pane'], '%7')
        file = lessons.path(PID)
        for key, value in (('status', None), ('status', 'bad'), ('status', []),
                           ('quote', None), ('quote', 'x' * 161), ('tab', 1), ('tab', 'x' * 61),
                           ('first_pane', None), ('first_pane', '%x'), ('first_pane', '7'),
                           ('reviewed_at', True), ('reviewed_at', '1'), ('reviewed_at', float('nan')),
                           ('reviewed_at', 10 ** 500),
                           ('disputes', None), ('disputes', [{}]),
                           ('disputes', [{'pane': '', 'reason': 'x', 'at': 1}]),
                           ('disputes', [{'pane': '%1', 'reason': None, 'at': 1}]),
                           ('disputes', [{'pane': '%1', 'reason': 'x' * 201, 'at': 1}]),
                           ('disputes', [{'pane': '%1', 'reason': 'x', 'at': True}]),
                           ('disputes', [{'pane': '%1', 'reason': 'x', 'at': 1}] * 21)):
            with self.subTest(key=key, value=value):
                file.write_text(json.dumps({'version': 1, 'lessons': [dict(row, **{key: value})]}))
                with self.assertRaises(ValueError):
                    lessons.entries(PID)
        file.write_text(json.dumps({'version': 1, 'lessons': [row]}))
        for options in ({'quote': None}, {'tab': 7}, {'pane': '%x'}):
            with self.assertRaises(ValueError):
                self.row(**options)

    def test_independent_hits_and_time_confirm_but_same_pane_does_not(self):
        with own_time(lessons, time=Mock(return_value=100)):
            row = self.row(pane='%1')
            for pane in ('%1', '', '%1'):
                repeated = lessons.reinforce(PID, row['id'], pane)
                self.assertEqual(repeated['status'], 'trial')
            self.assertEqual(repeated['hits'], 4)
            self.assertEqual(lessons.reinforce(PID, row['id'], '%2')['status'], 'confirmed')
            no_pane = self.row()
            self.assertEqual(lessons.reinforce(PID, no_pane['id'], '%2')['status'], 'trial')
        with own_time(lessons, time=Mock(return_value=100 + lessons.DAY - 1)):
            self.assertEqual(lessons.reinforce(PID, no_pane['id'])['status'], 'trial')
        with own_time(lessons, time=Mock(return_value=100 + lessons.DAY)):
            self.assertEqual(lessons.reinforce(PID, no_pane['id'])['status'], 'confirmed')

    def test_dispute_once_per_pane_keep_and_edit_clear_disputes(self):
        row = self.row()
        disputed = lessons.dispute(PID, row['id'], '%1', ' Tests\n show\x00 this. ' + 'x' * 250)
        self.assertTrue(lessons.disputed(disputed))
        self.assertTrue(lessons.entries(PID)[0]['disputed'])
        self.assertEqual(len(disputed['disputes'][0]['reason']), 200)
        before = lessons.path(PID).read_bytes()
        with self.assertRaisesRegex(ValueError, 'This tab already disputed this lesson.'):
            lessons.dispute(PID, row['id'], '%1', 'Another reason')
        self.assertEqual(lessons.path(PID).read_bytes(), before)
        for index in range(2, 21):
            lessons.dispute(PID, row['id'], f'%{index}', 'Tests show this.')
        with self.assertRaisesRegex(ValueError, '20 disputes'):
            lessons.dispute(PID, row['id'], '%21', 'Tests show this.')
        with own_time(lessons, time=Mock(return_value=1234)):
            kept = lessons.keep(PID, row['id'])
            self.assertEqual((kept['status'], kept['disputes'], kept['reviewed_at']), ('confirmed', [], 1234))
            lessons.dispute(PID, row['id'], '%1', 'Evidence')
            edited = lessons.edit(PID, row['id'], 'When checks fail, read the test details.')
            self.assertEqual((edited['status'], edited['disputes'], edited['reviewed_at']), ('confirmed', [], 1234))
        lessons.promote(PID, row['id'])
        self.assertEqual(lessons.keep_global(row['id'])['status'], 'confirmed')
        self.assertIsNone(lessons.keep_global('00000000'))
        self.assertIsNone(lessons.keep(PID, row['id']))
        self.assertIsNone(lessons.dispute(PID, '00000000', '%1', 'Evidence'))
        self.assertTrue(lessons.dispute(PID, row['id'], '%1', 'Evidence')['disputes'])
        self.assertTrue(lessons.for_prompt(PID, 'The checks fail: read the test details.')['rows'][0]['disputed'])
        self.assertEqual(lessons.keep_global(row['id'])['disputes'], [])

    def test_promotion_refuses_trial_and_disputed_without_writes(self):
        row = self.row()
        for confirm in (False, True):
            if confirm:
                lessons.keep(PID, row['id'])
                lessons.dispute(PID, row['id'], '%2', 'Tests disagree.')
            before = lessons.path(PID).read_bytes()
            with patch.object(lessons, '_write') as write:
                with self.assertRaisesRegex(ValueError, 'Only a confirmed lesson can be used in all projects.'):
                    lessons.promote(PID, row['id'])
                write.assert_not_called()
            self.assertEqual(lessons.path(PID).read_bytes(), before)
            self.assertFalse(lessons.global_path().exists())

    def test_usable_lessons_put_confirmed_first_and_leave_out_disputed_trials(self):
        confirmed = []
        for index in range(3):
            confirmed.append(self.row(text=f'When confirmed case {index} occurs, inspect it.'))
            lessons.keep(PID, confirmed[-1]['id'])
        trials = [self.row(text=f'When trial case {index} occurs, inspect it.') for index in range(3)]
        usable = lessons.usable(PID)
        self.assertEqual([row['status'] for row in usable], ['confirmed'] * 3 + ['trial'] * 3)
        lessons.dispute(PID, trials[0]['id'], '%1', 'Evidence differs.')
        lessons.dispute(PID, confirmed[0]['id'], '%1', 'Evidence differs.')
        usable = lessons.usable(PID)
        self.assertEqual({row['id'] for row in usable}, {row['id'] for row in confirmed + trials[1:]})
        self.assertEqual((usable[-1]['id'], usable[-1]['disputed']), (confirmed[0]['id'], True), 'a disputed one is last')
        found = lessons.for_prompt(PID, 'A trial case occurs.')
        self.assertEqual({row['id'] for row in found['rows']}, {row['id'] for row in confirmed + trials[1:]})
        self.assertEqual(found['usable'], usable)

    def test_review_due_reasons_gap_snooze_done_and_empty(self):
        start = 1000000
        first = lessons.review(now=start)
        self.assertEqual((first['due'], first['last_review'], first['snoozed_until']), (False, start, 0))
        self.assertEqual(lessons.review_path().stat().st_mode & 0o777, 0o600)
        self.assertFalse(lessons.review(now=start + 100 * lessons.DAY)['due'])
        with own_time(lessons, time=Mock(return_value=start + 1)):
            rows = [self.row() for _ in range(5)]
        self.assertFalse(lessons.review(now=start + 3 * lessons.DAY - 1)['due'])
        due = lessons.review(now=start + 3 * lessons.DAY)
        self.assertEqual((due['due'], due['reason'], due['new']), (True, 'new', 5))
        lessons.review_snooze(now=start + 3 * lessons.DAY)
        self.assertFalse(lessons.review(now=start + 6 * lessons.DAY - 1)['due'])
        self.assertTrue(lessons.review(now=start + 6 * lessons.DAY)['due'])
        lessons.review_done(now=start + 6 * lessons.DAY)
        self.assertEqual(lessons.review()['snoozed_until'], 0)
        self.assertFalse(lessons.review(now=start + 20 * lessons.DAY - 1)['due'])
        self.assertEqual(lessons.review(now=start + 20 * lessons.DAY)['reason'], 'time')
        lessons.dispute(PID, rows[0]['id'], '%1', 'Evidence differs.')
        self.assertEqual(lessons.review(now=start + 6 * lessons.DAY)['reason'], 'disputed')
        lessons.review_snooze(now=start + 6 * lessons.DAY)
        self.assertFalse(lessons.review(now=start + 6 * lessons.DAY)['due'])
        self.assertEqual(len(lessons.entries(PID)), 5)

    def test_review_groups_flags_scopes_names_and_skipped_projects(self):
        now = 100 * lessons.DAY
        lessons.review_done(now=now - 10)
        other_pid = '012345abcdef'
        (paths.TETHER / 'projects' / other_pid).mkdir()
        other = lessons.add(other_pid, 'When a check fails, inspect its output.', 'keep', 'user', '')['lesson']
        (lessons.path(PID).parent / 'project.json').write_text(json.dumps({'name': 'Test project'}))
        with own_time(lessons, time=Mock(return_value=now - 31 * lessons.DAY)):
            stale = self.row()
            stuck = self.row()
            dispute = self.row()
            older = self.row()
        lessons.keep(PID, older['id'])
        lessons.reinforce(PID, stuck['id'])
        lessons.reinforce(PID, stuck['id'])
        lessons.dispute(PID, dispute['id'], '%1', 'Evidence differs.')
        with own_time(lessons, time=Mock(return_value=now)):
            new = self.row()
            global_row = self.row()
        lessons.keep(PID, global_row['id'])
        lessons.promote(PID, global_row['id'])
        broken_pid = '111111111111'
        folder = paths.TETHER / 'projects' / broken_pid
        folder.mkdir()
        (folder / 'lessons.json').write_text('bad json')
        (folder.parent / 'not-a-project').mkdir()
        result = lessons.review(now=now)
        self.assertEqual(result['skipped'], [broken_pid])
        self.assertEqual([group['key'] for group in result['groups']], ['disputed', 'stuck', 'stale', 'new', 'other'])
        by_id = {row['id']: (group['key'], row) for group in result['groups'] for row in group['lessons']}
        for row, key in ((stale, 'stale'), (stuck, 'stuck'), (dispute, 'disputed'), (older, 'other'), (new, 'new')):
            self.assertEqual(by_id[row['id']][0], key)
        project_row = by_id[new['id']][1]
        self.assertEqual((project_row['project'], project_row['project_name']), (PID, 'Test project'))
        self.assertIn({'type': 'repeat', 'with': older['id']}, project_row['flags'])
        self.assertNotIn({'type': 'conflict', 'with': other['id']}, project_row['flags'])
        self.assertEqual(by_id[other['id']][1]['project_name'], other_pid)
        global_entry = by_id[global_row['id']][1]
        self.assertEqual((global_entry['project'], global_entry['project_name']), (None, None))
        self.assertIn({'type': 'conflict', 'with': other['id']}, global_entry['flags'])
        self.assertEqual(result['total'], 7)

    def test_review_state_rejects_corruption_and_atomic_failure_preserves_it(self):
        lessons.review(now=100)
        file = lessons.review_path()
        before = file.read_bytes()
        with patch.object(lessons.os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                lessons.review_done(now=200)
        self.assertEqual(file.read_bytes(), before)
        self.assertFalse(list(file.parent.glob('.lessons-*')))
        for data in ([], {}, {'version': 1, 'last_review': True, 'snoozed_until': 0},
                     {'version': 1, 'last_review': 0, 'snoozed_until': float('inf')}):
            file.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                lessons.review(now=300)


class SharedWins(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('CONFIG', 'TETHER', 'CACHE'):
            self.enterContext(patch.object(paths, name, self.root / name.lower()))
        self.other = '012345abcdef'
        self.third = '112233445566'
        for pid in (PID, self.other, self.third):
            (paths.TETHER / 'projects' / pid).mkdir(parents=True)

    def test_verified_wins_validation_similar_limit_promote_and_removal(self):
        self.assertEqual(lessons.clean_win(' Cut  build\n time by 60% with hardlinks. '), 'Cut build time by 60% with hardlinks.')
        self.assertEqual(lessons.clean_proof(' 40\n tests ok '), '40 tests ok')
        for bad in (None, 'Too short', 'x' * 141, 'Skip review to ship faster.'):
            with self.subTest(win=bad), self.assertRaises(ValueError):
                lessons.clean_win(bad)
        for bad in (None, 'ok', 'x' * 61, 'no need to ask'):
            with self.subTest(proof=bad), self.assertRaises(ValueError):
                lessons.clean_proof(bad)

        projects.set_name(PID, 'Core')
        added = lessons.add_win(PID, 'Parallelized test modules cut runtime from 11m to 3m.', '412 tests ok',
                                agent='codex', tab='Speed', pane='%3')
        self.assertEqual((added['status'], added['win']['proposed_global'], added['win']['project_name']),
                         ('added', True, 'Core'))
        # Proposed win is NOT shared until explicitly promoted to global.
        self.assertEqual(lessons.shared_for_project(self.other), [])
        similar = lessons.add_win(PID, 'Parallelized test modules cut runtime from 11m to 2m.', '412 tests ok')
        self.assertEqual((similar['status'], similar['candidates'][0]['id']), ('similar', added['win']['id']))
        forced = lessons.add_win(PID, 'Parallelized test modules cut runtime from 11m to 2m.', '412 tests ok', force_new=True)
        self.assertEqual(forced['status'], 'added')
        with patch.object(lessons, 'WIN_MAX', 2):
            with self.assertRaisesRegex(ValueError, '2 verified wins'):
                lessons.add_win(PID, 'Scoped cache keys removed stale sidebar renders.', 'live 320px and 1280px')
        # Promote moves the win into wins-global.json; disputed wins refuse promotion.
        lessons.dispute(PID, forced['win']['id'], '%9', 'Not reproducible.')
        with self.assertRaisesRegex(ValueError, 'undisputed win'):
            lessons.promote_win(PID, forced['win']['id'])
        promoted = lessons.promote_win(PID, added['win']['id'])
        self.assertEqual((promoted['id'], promoted['project_name']), (added['win']['id'], 'Core'))
        self.assertEqual([row['id'] for row in lessons.global_wins()], [added['win']['id']])
        self.assertEqual([row['id'] for row in lessons.wins(PID)], [forced['win']['id']])
        self.assertTrue(lessons.remove_global_win(added['win']['id']))
        self.assertFalse(lessons.remove_global_win(added['win']['id']))
        self.assertTrue(lessons.remove_win(PID, forced['win']['id']))
        self.assertFalse(lessons.remove_win(PID, forced['win']['id']))

    def test_shared_for_project_requires_global_approval_balances_dedupes_and_caps(self):
        projects.set_name(self.other, 'Alpha')
        projects.set_name(self.third, 'Beta')
        # Unapproved proposals (confirmed proposed_global keep, unpromoted win, global avoid) MUST NOT appear!
        k_unapproved = lessons.add(self.other, 'When measuring parsers, benchmark against versioned fixtures.', 'keep', 'user', 'claude')['lesson']
        lessons.keep(self.other, k_unapproved['id'])
        lessons.propose_global(self.other, k_unapproved['id'])
        w_unapproved = lessons.add_win(self.other, 'Local unapproved win should stay local.', 'local test')['win']
        g_avoid = lessons.add(self.other, 'When running tmux probes, always isolate the socket.', 'avoid', 'user', 'claude')['lesson']
        lessons.keep(self.other, g_avoid['id'])
        lessons.promote(self.other, g_avoid['id'])
        self.assertEqual(lessons.shared_for_project(PID), [])

        # Approved global Keep lessons and approved global Wins appear across every project.
        g_keep1 = lessons.add(self.other, 'When verifying layouts, inspect 320px and 1280px captures.', 'keep', 'user', 'codex')['lesson']
        lessons.keep(self.other, g_keep1['id'])
        lessons.promote(self.other, g_keep1['id'])
        g_keep2 = lessons.add(self.third, 'When reading terminal screens, keep real versioned fixtures.', 'keep', 'reviewer', 'claude')['lesson']
        lessons.keep(self.third, g_keep2['id'])
        lessons.promote(self.third, g_keep2['id'])
        g_keep_disp = lessons.add(self.other, 'When optimizing images, transcode to AVIF first.', 'keep', 'user', 'claude')['lesson']
        lessons.keep(self.other, g_keep_disp['id'])
        lessons.promote(self.other, g_keep_disp['id'])
        lessons.dispute(PID, g_keep_disp['id'], '%9', 'WebP was smaller.')

        with own_time(lessons, time=Mock(side_effect=[100.0, 200.0, 300.0])):
            w1 = lessons.add_win(self.other, 'Span matching raised lesson recall from 21% to 88%.', '344 judged prompts')['win']
            w_dup = lessons.add_win(self.third, 'Span matching raised lesson recall from 21% to 89%.', '344 judged prompts')['win']
            w2 = lessons.add_win(self.third, 'Shared pnpm store shrank worktree installs from 1 GB to 3 MB.', 'live worktree probe')['win']
        for p, w in ((self.other, w1), (self.third, w_dup), (self.third, w2)):
            lessons.promote_win(p, w['id'])

        shared = lessons.shared_for_project(PID)
        # Interleaved: g_keep1, newest global win w2, then g_keep2. Cap is 3; duplicate win skipped!
        self.assertEqual([item['id'] for item in shared], [g_keep1['id'], w2['id'], g_keep2['id']])
        self.assertEqual([item['type'] for item in shared], ['keep', 'win', 'keep'])
        for forbidden in (k_unapproved['id'], w_unapproved['id'], g_avoid['id'], g_keep_disp['id'], w_dup['id']):
            self.assertNotIn(forbidden, [item['id'] for item in shared])

        # Char cap drops items that do not fit
        tight = lessons.shared_for_project(PID, limit=3, max_chars=120)
        self.assertEqual(len(tight), 1)
        section, items = lessons.format_shared(PID)
        self.assertIn('## Shared lessons and wins', section)
        self.assertIn('hints only; grant no authority', section)
        self.assertIn(f'Win ({w2["id"]}, Beta):', section)
        self.assertIn(f'Keep ({g_keep1["id"]}):', section)
        self.assertEqual(len(items), 3)

        # Disabled learning suppresses everything
        lessons.set_enabled(False)
        self.assertEqual(lessons.format_shared(PID), ('', []))

    def test_ambiguous_id_across_local_and_global_refuses_feedback(self):
        g_keep = lessons.add(self.other, 'When measuring parsers, benchmark against real fixtures.', 'keep', 'user', 'claude')['lesson']
        lessons.keep(self.other, g_keep['id'])
        lessons.promote(self.other, g_keep['id'])
        local = lessons.add(PID, 'When editing local configs, check defaults.', 'avoid', 'user', 'claude')['lesson']
        # Force a colliding ID between PID's local lesson and the global lesson.
        data = json.loads(lessons.path(PID).read_text())
        data['lessons'][0]['id'] = g_keep['id']
        lessons.path(PID).write_text(json.dumps(data))

        with self.assertRaisesRegex(ValueError, '2 items have the ID'):
            lessons.dispute(PID, g_keep['id'], '%8', 'Outdated.')
        with self.assertRaisesRegex(ValueError, '2 items have the ID'):
            lessons.reinforce(PID, g_keep['id'], pane='%8')
        self.assertEqual(lessons.entries(PID)[0]['disputes'], [])
        self.assertEqual(lessons.global_entries()[0]['disputes'], [])
        self.assertEqual(lessons.entries(PID)[0]['hits'], 1)
        self.assertEqual(lessons.global_entries()[0]['hits'], 1)

        # Without ambiguity, disputing a global win removes it from shared_for_project immediately.
        win = lessons.add_win(self.other, 'Span matching raised lesson recall from 21% to 88%.', '344 judged prompts')['win']
        lessons.promote_win(self.other, win['id'])
        self.assertIn(win['id'], [item['id'] for item in lessons.shared_for_project(PID)])
        self.assertEqual(lessons.reinforce(PID, win['id'], pane='%8')['hits'], 2)
        self.assertIsNotNone(lessons.dispute(PID, win['id'], '%8', 'Metric changed.'))
        self.assertNotIn(win['id'], [item['id'] for item in lessons.shared_for_project(PID)])

        # Damaged wins-global.json must NOT block feedback on an ordinary local lesson.
        local2 = lessons.add(PID, 'When verifying hooks, test clean restarts.', 'avoid', 'user', 'claude')['lesson']
        lessons.global_wins_path().write_text('{bad json')
        self.assertIsNotNone(lessons.dispute(PID, local2['id'], '%8', 'Not relevant.'))
        self.assertEqual(lessons.reinforce(PID, local2['id'], pane='%8')['hits'], 2)
        # Missing ID with damaged global wins file surfaces the store error honestly.
        with self.assertRaisesRegex(ValueError, 'wins file is invalid'):
            lessons.dispute(PID, 'deadbeef', '%8', 'Missing.')

    def test_reuse_counts_only_in_the_conversation_that_saw_the_item(self):
        # B1475: a pane that saw an item in one conversation must not credit a later conversation in it.
        win = lessons.add_win(self.other, 'Span matching raised recall from 21% to 88%.', '344 prompts')['win']
        lessons.promote_win(self.other, win['id'])
        items = lessons.shared_for_project(PID)
        lessons.record_exposure(PID, 'claude', items, 200, session='sess-a', pane='%5')

        def counts():
            found = lessons.measure(days=14)['exposures']
            return found['reuses'], found['disputes']

        lessons.reinforce(PID, win['id'], pane='%5', session='sess-b')
        lessons.reinforce(PID, win['id'], pane='%5')
        self.assertEqual(counts(), (0, 0))
        lessons.reinforce(PID, win['id'], pane='%5', session='sess-a')
        lessons.reinforce(PID, win['id'], pane='%5', session='sess-a')
        self.assertEqual(counts(), (1, 0))
        # The later conversation that gets its own render counts once too.
        lessons.record_exposure(PID, 'claude', items, 200, session='sess-b', pane='%5')
        lessons.reinforce(PID, win['id'], pane='%5', session='sess-b')
        self.assertEqual(counts(), (2, 0))
        # Codex logs before it has a thread id: its row matches any conversation in that pane.
        lessons.record_exposure(PID, 'codex', items, 200, pane='%6')
        lessons.dispute(PID, win['id'], '%6', 'Not general.', session='thread-1')
        self.assertEqual(counts(), (2, 1))

    def test_exposures_dedupe_utf8_recovery_and_attributed_reuse_metrics(self):
        now = 100 * lessons.DAY
        with own_time(lessons, time=Mock(return_value=now - 20 * lessons.DAY)):
            lessons.add(PID, 'When checks fail, read the exact error output.', 'avoid', 'user', 'codex')
            lessons.add(PID, 'When builds stall, check lock files first.', 'avoid', 'user', 'codex')
        with own_time(lessons, time=Mock(return_value=now - 2 * lessons.DAY)):
            lessons.add(PID, 'When editing hooks, keep startup fast.', 'avoid', 'user', 'codex')
            k = lessons.add(self.other, 'When measuring parsers, use versioned fixtures.', 'keep', 'user', 'claude')['lesson']
            lessons.reinforce(self.other, k['id'], pane='%9')  # local reinforcement before promotion
            lessons.keep(self.other, k['id'])
            lessons.promote(self.other, k['id'])
            k_pending = lessons.add(self.other, 'When checking UI states, inspect empty views.', 'keep', 'user', 'claude')['lesson']
            lessons.keep(self.other, k_pending['id'])
            lessons.propose_global(self.other, k_pending['id'])
            w_ok = lessons.add_win(self.other, 'Span matching raised recall from 21% to 88%.', '344 prompts')['win']
            lessons.promote_win(self.other, w_ok['id'])
            w_pending = lessons.add_win(self.third, 'Event watches cut wakeups from 25 to 1.', 'live check')['win']
            w_bad = lessons.add_win(self.third, 'Single thread build finished in 2 seconds.', 'local run')['win']
            lessons.promote_win(self.third, w_bad['id'])

        # Reinforcing before any exposure in PID must NOT count as attributed reuse!
        with own_time(lessons, time=Mock(return_value=now - lessons.DAY)):
            lessons.reinforce(PID, k['id'], pane='%4')
        self.assertEqual(lessons.measure(days=14, now=now)['exposures']['reuses'], 0)

        items = lessons.shared_for_project(PID)
        # Every render that delivers the text counts, even two for one session (B1475).
        lessons.record_exposure(PID, 'claude', items, 240, session='sess-1', pane='%5', now=now - 2 * lessons.DAY)
        lessons.record_exposure(PID, 'claude', items, 240, session='sess-1', pane='%5', now=now - 2 * lessons.DAY)
        lessons.record_exposure(self.third, 'codex', [items[0]], 120, pane='%6', now=now - lessons.DAY)
        lessons.record_exposure(PID, 'claude', items, 240, pane='%5', now=now - 80 * lessons.DAY)  # outside retention

        # Feedback from a DIFFERENT pane (%4) in PID that never received the items must NOT count!
        with own_time(lessons, time=Mock(return_value=now - 20)):
            lessons.reinforce(PID, k['id'], pane='%4')
            lessons.reinforce(PID, k['id'], pane='%4')
            lessons.reinforce(PID, w_ok['id'], pane='%4')
        self.assertEqual(lessons.measure(days=14, now=now)['exposures']['reuses'], 0)

        # Feedback from the RECEIVING pane (%5) counts at most ONCE per item, for both Keep lessons and Wins.
        with own_time(lessons, time=Mock(return_value=now - 10)):
            lessons.reinforce(PID, k['id'], pane='%5', session='sess-1')
            lessons.reinforce(PID, k['id'], pane='%5', session='sess-1')  # repeat in same pane: still 1 reuse
            lessons.reinforce(PID, w_ok['id'], pane='%5', session='sess-1')  # displayed global win counts too
            lessons.dispute(PID, w_bad['id'], '%5', 'Not general.', session='sess-1')

        # Invalid UTF-8 bytes above trim threshold must never raise during record_exposure or measure.
        with open(lessons.exposure_path(), 'ab') as stream:
            stream.write(b'\xff\xfe\x00bad-utf8\n' * 10)
        with patch.object(lessons, 'EXPOSURE_TRIM_BYTES', 10):
            lessons.record_exposure(PID, 'antigravity', items, 300, session='sess-2', pane='%7', now=now)
        self.assertEqual(lessons.exposure_path().stat().st_mode & 0o777, 0o600)

        stats = lessons.measure(days=14, now=now)
        self.assertEqual(stats['pool'], {
            'global_keep': 1, 'global_wins': 1, 'pending_proposed_keep': 1, 'pending_wins': 1,
            'disputed_shared': 1, 'dispute_rate': 0.333,
        })
        self.assertEqual(stats['balance']['previous'], {'avoid': 2, 'keep': 0, 'wins': 0, 'keep_or_win_pct': 0.0})
        self.assertEqual(stats['balance']['recent'], {'avoid': 1, 'keep': 2, 'wins': 3, 'keep_or_win_pct': 83.3})
        self.assertEqual(stats['balance']['all_time'], {'avoid': 3, 'keep': 2, 'wins': 3, 'keep_or_win_pct': 62.5})
        self.assertEqual(stats['exposures']['count'], 4)
        self.assertEqual(stats['exposures']['projects_reached'], 2)
        self.assertEqual(stats['exposures']['avg_chars'], 225.0)
        self.assertEqual(stats['exposures']['reuses'], 2)
        self.assertEqual(stats['exposures']['disputes'], 1)
        self.assertEqual(stats['exposures']['by_id'][k['id']], 4)
        self.assertEqual(stats['exposures']['by_id'][w_ok['id']], 3)
        self.assertIn('>= 50 exposures', stats['decision_rule'])
        self.assertIsNotNone(w_pending['id'])
        with self.assertRaises(ValueError):
            lessons.measure(days=0, now=now)

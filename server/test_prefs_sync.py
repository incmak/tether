import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import prefs_sync


class PrefsSyncTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(prefs_sync, 'FILE', Path(self.folder.name) / 'prefs.json')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.folder.cleanup)

    def test_r11_drafts_report_all_invalid_ids_and_save_nothing(self):
        valid = {'text': 'valid', 'at': 42}
        drafts = {'z': {'text': 'x' * 20001, 'at': 42}, 'valid': valid,
                  'a': {'text': 'invalid stamp', 'at': 43, 'stamp': [12, 'bad tab']}}
        with self.assertRaisesRegex(ValueError, r'^Invalid preference: drafts\.$') as result:
            prefs_sync.save({'theme': 'dark', 'drafts': drafts})
        self.assertEqual(prefs_sync.load(), {'prefs': {}, 'version': 0})
        self.assertFalse(prefs_sync.FILE.exists())
        self.assertEqual(result.exception.invalid, {'drafts': ['a', 'z']})

    def test_r11_draft_error_limits_the_sorted_ids(self):
        drafts = {str(i): {'text': 3, 'at': 42} for i in reversed(range(201))}
        with self.assertRaises(ValueError) as result:
            prefs_sync.save({'drafts': drafts})
        self.assertEqual(result.exception.invalid, {'drafts': sorted(drafts)[:200]})

    def test_r11_draft_times_must_be_finite(self):
        for value in ('NaN', 'Infinity', '-Infinity'):
            with self.subTest(at=value):
                body = json.loads('{"drafts": {"chat": {"text": "draft", "at": %s}}}' % value)
                with self.assertRaisesRegex(ValueError, r'^Invalid preference: drafts\.$') as result:
                    prefs_sync.save(body)
                self.assertEqual(result.exception.invalid, {'drafts': ['chat']})
                self.assertFalse(prefs_sync.FILE.exists())

    def test_default_session_folder_round_trip_and_resolution(self):
        home = Path(self.folder.name)
        project = home / 'project with spaces'
        project.mkdir()
        with mock.patch.object(prefs_sync.paths, 'HOME', home):
            self.assertEqual(prefs_sync.session_folder(), str(home))
            prefs_sync.save({'sessionFolder': '~/project with spaces'})
            self.assertEqual(prefs_sync.load()['prefs']['sessionFolder'], '~/project with spaces')
            self.assertEqual(prefs_sync.session_folder(), str(project))
            prefs_sync.save({'sessionFolder': str(project)})
            self.assertEqual(prefs_sync.session_folder(), str(project))
            project.rmdir()
            with self.assertRaisesRegex(ValueError, 'unavailable'):
                prefs_sync.session_folder()
            prefs_sync.save({'sessionFolder': ''})
            self.assertEqual(prefs_sync.session_folder(), str(home))

    def test_invalid_default_session_folder_does_not_change_preferences(self):
        home = Path(self.folder.name)
        file = home / 'file'
        file.write_text('text')
        with mock.patch.object(prefs_sync.paths, 'HOME', home):
            for value in ('relative/path', '~other/folder', '~/missing', str(file), 'a' * 1025, '~/x\n', None, 42):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    prefs_sync.save({'sessionFolder': value})
        self.assertEqual(prefs_sync.load()['version'], 0)

    def test_bad_entries_name_the_key_and_do_not_save_the_batch(self):
        for key, value in (('drafts', {'%1': {'text': 5, 'at': 1}}),
                           ('repos', {'/project': [42]}),
                           ('waitingOrder', 'sideways')):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, rf'^Invalid preference: {key}\.$'):
                    prefs_sync.save({'theme': 'dark', key: value})
                self.assertEqual(prefs_sync.load(), {'prefs': {}, 'version': 0})
                self.assertFalse(prefs_sync.FILE.exists())
        original = prefs_sync.save({'theme': 'light'})
        contents = prefs_sync.FILE.read_bytes()
        with self.assertRaisesRegex(ValueError, r'^Invalid preference: drafts\.$'):
            prefs_sync.save({'theme': 'dark', 'drafts': {'%1': {}}})
        self.assertEqual(prefs_sync.load(), original)
        self.assertEqual(prefs_sync.FILE.read_bytes(), contents)

    def test_session_folder_keeps_its_validation_message(self):
        for value, message in (('relative/path', r'^Use an absolute folder path'),
                               (42, r'^Use an absolute folder path'),
                               (str(Path(self.folder.name) / 'missing'), r'^The default session folder is unavailable\.')):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, message):
                prefs_sync.save({'theme': 'dark', 'sessionFolder': value})
        self.assertEqual(prefs_sync.load(), {'prefs': {}, 'version': 0})
        self.assertFalse(prefs_sync.FILE.exists())

    def test_empty_store_is_version_zero(self):
        self.assertEqual(prefs_sync.load(), {'prefs': {}, 'version': 0})

    def test_time_zone_syncs_only_known_iana_names(self):
        stored = prefs_sync.save({'timeZone': 'Pacific/Auckland'})
        self.assertEqual(stored['prefs'], {'timeZone': 'Pacific/Auckland'})
        for value in ('../etc', 'Not/AZone', '', 'a' * 65, 42):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, r'^Invalid preference: timeZone\.$'):
                prefs_sync.save({'timeZone': value})
        self.assertEqual(prefs_sync.load(), stored)

    def test_changed_keys_merge_and_bump_version(self):
        prefs_sync.save({'pinned': ['$1'], 'theme': 'dark'})
        stored = prefs_sync.save({'paneOrder': {'$1': ['%2', '%1']}})
        self.assertEqual(stored['version'], 2)
        self.assertEqual(stored['prefs'], {'pinned': ['$1'], 'theme': 'dark', 'paneOrder': {'$1': ['%2', '%1']}})
        self.assertEqual(prefs_sync.load(), stored)

    def test_color_scheme_syncs(self):
        # The page syncs 'scheme' with every first save; refusing it failed every prefs save from that device.
        self.assertEqual(prefs_sync.save({'scheme': 'claude', 'theme': 'dark'})['prefs'], {'scheme': 'claude', 'theme': 'dark'})

    def test_waiting_order_round_trip(self):
        for value in ('newest', 'oldest'):
            with self.subTest(value=value):
                stored = prefs_sync.save({'waitingOrder': value})
                self.assertEqual(stored['prefs']['waitingOrder'], value)
                self.assertEqual(prefs_sync.load(), stored)

    def test_friday_acts_syncs_only_booleans(self):
        for value in (True, False):
            with self.subTest(value=value):
                stored = prefs_sync.save({'fridayActs': value})
                self.assertIs(stored['prefs']['fridayActs'], value)
                self.assertEqual(prefs_sync.load(), stored)
        for value in (1, 'false'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, r'^Invalid preference: fridayActs\.$'):
                prefs_sync.save({'fridayActs': value})
        self.assertEqual(prefs_sync.load(), stored)

    def test_invalid_waiting_order_does_not_save(self):
        for value in ('sideways', 42):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, r'^Invalid preference: waitingOrder\.$'):
                prefs_sync.save({'waitingOrder': value})
        self.assertEqual(prefs_sync.load()['version'], 0)

    def test_main_model_round_trip_and_rejects_unknown(self):
        for value in ('auto', 'claude', 'codex', 'none'):
            with self.subTest(value=value):
                self.assertEqual(prefs_sync.save({'mainModel': value})['prefs']['mainModel'], value)
        for value in ('gpt', 7):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, r'^Invalid preference: mainModel\.$'):
                prefs_sync.save({'mainModel': value})

    def test_sidebar_preferences_round_trip(self):
        values = {'colors': {'$6': 'red', '%12': 'purple'},
                  'groups': [{'id': 'project-1', 'name': ' Project '}],
                  'groupOf': {'$6': 'project-1'}, 'groupBy': 'custom', 'sort': 'name'}
        expected = dict(values, groups=[{'id': 'project-1', 'name': 'Project'}])
        self.assertEqual(prefs_sync.save(values)['prefs'], expected)
        self.assertEqual(prefs_sync.load()['prefs'], expected)
        for group_by in ('custom', 'folder', 'agent', 'none'):
            self.assertEqual(prefs_sync.save({'groupBy': group_by})['prefs']['groupBy'], group_by)
        for sort in ('smart', 'manual', 'name', 'recent', 'legacy-unknown'):
            self.assertEqual(prefs_sync.save({'sort': sort})['prefs']['sort'], sort)

    def test_sidebar_colors_drop_invalid_entries(self):
        colors = {'$1': 'red', '%2': 'orange', '$3': 'yellow', '%4': 'green', '$5': 'blue', '%6': 'purple',
                  '$7': 'pink', '$8': [], 'session': 'red', '%x': 'red', '$-1': 'red', '$1\n': 'red', 1: 'red'}
        self.assertEqual(prefs_sync.save({'colors': colors})['prefs']['colors'],
                         {'$1': 'red', '%2': 'orange', '$3': 'yellow', '%4': 'green', '$5': 'blue', '%6': 'purple'})

    def test_sidebar_groups_drop_invalid_items_and_keep_twenty(self):
        bad = [None, [], 'name', {}, {'id': 'Uppercase', 'name': 'No'}, {'id': 'bad_id', 'name': 'No'},
               {'id': '', 'name': 'No'}, {'id': 'a' * 41, 'name': 'No'}, {'id': 1, 'name': 'No'},
               {'id': 'valid', 'name': None}, {'id': 'valid', 'name': ' '}, {'id': 'valid', 'name': 'n' * 41}]
        good = [{'id': str(index).ljust(40, 'a'), 'name': '  ' + 'n' * 40 + '  '} for index in range(21)]
        self.assertEqual(prefs_sync.save({'groups': bad + good})['prefs']['groups'],
                         [{'id': item['id'], 'name': 'n' * 40} for item in good[:20]])

    def test_sidebar_group_assignments_drop_bad_ids(self):
        assignments = {'$6': 'project-1', '%12': 'project-1', 'session': 'project-1', '$7': '',
                       '$8': 'Uppercase', '$9': 'a' * 41, '$10': [], '$11': 'a' * 40}
        self.assertEqual(prefs_sync.save({'groupOf': assignments})['prefs']['groupOf'],
                         {'$6': 'project-1', '$11': 'a' * 40})

    def test_sidebar_keys_use_last_write_wins_and_can_clear(self):
        prefs_sync.save({'colors': {'$1': 'red'}, 'groups': [{'id': 'one', 'name': 'One'}],
                         'groupOf': {'$1': 'one'}, 'groupBy': 'folder', 'theme': 'dark'})
        stored = prefs_sync.save({'colors': {'%2': 'blue'}, 'groups': [], 'groupOf': {}, 'groupBy': 'none'})
        self.assertEqual(stored['prefs'], {'colors': {'%2': 'blue'}, 'groups': [], 'groupOf': {},
                                          'groupBy': 'none', 'theme': 'dark'})
        self.assertEqual(prefs_sync.save({'colors': {}})['prefs']['colors'], {})
        self.assertEqual(prefs_sync.load()['version'], 3)

    def test_sidebar_bad_types_and_group_mode_do_not_save(self):
        for change in ({'colors': []}, {'groups': {}}, {'groupOf': []}, {'groupBy': 'unknown'},
                       {'groupBy': []}, {'sort': None}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                prefs_sync.save(change)
        self.assertEqual(prefs_sync.load()['version'], 0)

    def test_side_pins_round_trip(self):
        pins = [{'pane': '%12', 'note': 'Review the plan'}, {'pane': '%3'}]
        stored = prefs_sync.save({'sidePins': pins})
        self.assertEqual(stored['prefs']['sidePins'], pins)
        self.assertEqual(prefs_sync.load(), stored)
        limits = [{'pane': str(index).ljust(64, 'x'), 'note': 'n' * 60} for index in range(40)]
        self.assertEqual(prefs_sync.save({'sidePins': limits})['prefs']['sidePins'], limits)
        self.assertEqual(prefs_sync.save({'sidePins': []})['prefs']['sidePins'], [])

    def test_rejects_invalid_side_pins(self):
        bad = [None, {}, '%1', [None], ['%1'], [{}], [{'note': 'Missing pane'}],
               [{'pane': 1}], [{'pane': ''}], [{'pane': 'p' * 65}],
               [{'pane': '%1', 'note': None}], [{'pane': '%1', 'note': 1}],
               [{'pane': '%1', 'note': 'n' * 61}], [{'pane': '%1', 'extra': True}],
               [{'pane': '%1'}, {'pane': '%1', 'note': 'Duplicate'}],
               [{'pane': str(index)} for index in range(41)]]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, r'^Invalid preference: sidePins\.$'):
                    prefs_sync.save({'sidePins': value})
        self.assertEqual(prefs_sync.load()['version'], 0)

    def test_seen_keeps_the_latest_mark_per_pane(self):
        prefs_sync.save({'seen': {'%1': 200, '%2': 100}})
        stored = prefs_sync.save({'seen': {'%1': 150, '%3': 300}})
        self.assertEqual(stored['prefs']['seen'], {'%2': 100, '%1': 200, '%3': 300})

    def test_drafts_keep_the_newest_edit_and_old_clears_expire(self):
        now = time.time()
        prefs_sync.save({'drafts': {'%1': {'text': 'phone', 'at': now - 10}, '%2': {'text': 'keep', 'at': now - 30}}})
        stored = prefs_sync.save({'drafts': {'%1': {'text': 'older desktop copy', 'at': now - 20}, '%2': {'text': '', 'at': now}}})
        self.assertEqual(stored['prefs']['drafts'], {'%1': {'text': 'phone', 'at': now - 10}, '%2': {'text': '', 'at': now}})
        merged = prefs_sync.merge_drafts(stored['prefs']['drafts'], {}, now=now + prefs_sync.CLEARED_KEEP + 1)
        self.assertEqual(merged, {'%1': {'text': 'phone', 'at': now - 10}})
        with self.assertRaises(ValueError):
            prefs_sync.save({'drafts': {'%1': {'text': 5, 'at': 1}}})

    def test_archived_sessions_and_desktop_layout_sync(self):
        layout = {'desktop': {'count': 2, 'panes': ['%1', '%4'], 'focus': 0, 'cols': {'2': [0.6]}, 'row': 0.5, 'inbox': True, 'sidebar': True}}
        archived_tabs = {'%1': {'thread': 'old-thread', 'dir': '/work'}, '%4': {'thread': None, 'dir': '/shell'}}
        stored = prefs_sync.save({'archived': {'$3': 'old-work'}, 'archivedTabs': archived_tabs, 'layout': layout})
        self.assertEqual(stored['prefs'], {'archived': {'$3': 'old-work'}, 'archivedTabs': archived_tabs, 'layout': layout})
        self.assertEqual(prefs_sync.load(), stored)
        with self.assertRaises(ValueError):
            prefs_sync.save({'archived': ['$3']})
        with self.assertRaises(ValueError):
            prefs_sync.save({'archivedTabs': ['%1']})

    def test_project_switches_sync_and_refuse_bad_ids(self):
        good = {'projectMode': False, 'projectsOff': ['0123456789ab'], 'projectIcons': {'0123456789ab': 'git-branch'}, 'projectAlerts': {'0123456789ab': 'urgent'}, 'projectParents': {'0123456789ab': 'ba9876543210'}}
        self.assertEqual(prefs_sync.save(good)['prefs'], good)
        for bad in ({'projectMode': 1}, {'projectsOff': ['../x']}, {'projectsOff': [7]}, {'projectsOff': ['0123456789ab'] * 501},
                    {'projectIcons': {'../x': 'bug'}}, {'projectIcons': {'0123456789ab': 'a b'}}, {'projectAlerts': {'0123456789ab': 'loud'}}, {'projectParents': {'0123456789ab': 'Garden'}}, {'projectAlerts': {'0123456789ab': 1}}):
            with self.subTest(bad=str(bad)[:40]), self.assertRaises(ValueError):
                prefs_sync.save(bad)

    def test_helper_tab_filter_syncs(self):
        shown = {'%2': {'thread': 'review-thread', 'dir': '/work'}}
        stored = prefs_sync.save({'hideHelpers': False, 'shownHelpers': shown})
        self.assertEqual(stored['prefs'], {'hideHelpers': False, 'shownHelpers': shown})
        self.assertEqual(prefs_sync.load(), stored)
        for bad in ({'hideHelpers': 'yes'}, {'shownHelpers': ['%2']}):
            with self.assertRaises(ValueError):
                prefs_sync.save(bad)

    def test_rejects_unknown_or_badly_typed_keys(self):
        for changes in ({}, {'selected': '%1'}, {'pinned': 'x'}, {'showPaths': 1}, []):
            with self.assertRaises(ValueError):
                prefs_sync.save(changes)
        self.assertEqual(prefs_sync.load()['version'], 0)


class PrefsStampTests(unittest.TestCase):
    setUp = PrefsSyncTests.setUp

    def _post(self, key, value, at, browser='a', tab='tab'):
        return prefs_sync.save({key: value}, stamps={key: [at, tab]}, browser=browser)

    def test_equal_stamp_is_skipped(self):
        self._post('theme', 'dark', 10)
        reply = self._post('theme', 'light', 10)
        self.assertEqual(reply['skipped'], ['theme'])
        self.assertEqual(reply['prefs']['theme'], 'dark')

    def test_older_stamp_is_skipped_and_newer_applies(self):
        self._post('theme', 'dark', 10, tab='a')
        self.assertEqual(self._post('theme', 'light', 9, tab='z')['skipped'], ['theme'])
        self.assertEqual(self._post('theme', 'light', 10, tab='b')['prefs']['theme'], 'light')
        self.assertEqual(self._post('theme', 'dark', 10, tab='a')['skipped'], ['theme'])
        self.assertEqual(self._post('theme', 'system', 11, tab='a')['prefs']['theme'], 'system')

    def test_other_browser_and_undo_keep_stamps(self):
        self._post('order', ['a'], 10)
        self._post('order', ['b'], 1, browser='b')
        self.assertEqual(self._post('order', ['old'], 9)['prefs']['order'], ['b'])
        prefs_sync.save({'order': ['undo']})
        self.assertEqual(self._post('order', ['old'], 9)['skipped'], ['order'])
        self.assertEqual(prefs_sync.load()['prefs']['order'], ['undo'])
        prefs_sync.save({'paneOrder': {'unseen': ['undo']}})
        self.assertEqual(self._post('paneOrder', {'unseen': ['first']}, 1)['prefs']['paneOrder'], {'unseen': ['first']})

    def test_restart_keeps_stamps(self):
        import importlib.util
        self._post('theme', 'dark', 10)
        spec = importlib.util.spec_from_file_location('reopened_prefs_sync', prefs_sync.__file__)
        reopened = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reopened)
        reopened.FILE = prefs_sync.FILE
        self.assertEqual(reopened.save({'theme': 'light'}, {'theme': [9, 'tab']}, 'a')['skipped'], ['theme'])
        self.assertEqual(reopened.load()['prefs']['theme'], 'dark')
        self.assertNotIn('stamps', reopened.load())

    def test_malformed_or_missing_context_is_unstamped(self):
        for stamps, browser in [(None, None), ([], 'a'), ({'theme': [1, 'tab']}, []),
                                ({'theme': [1, 'tab']}, None), ({'theme': [False, 'tab']}, 'a'),
                                ({'theme': [1.5, 'tab']}, 'a'), ({'theme': [1, {}]}, 'a')]:
            with self.subTest(stamps=stamps, browser=browser):
                self._post('theme', 'dark', 11)
                reply = prefs_sync.save({'theme': 'light'}, stamps, browser)
                self.assertEqual(reply['prefs']['theme'], 'light')
                self.assertEqual(reply.get('skipped', []), [])

    def test_33rd_browser_drops_the_oldest_stamp(self):
        import json
        for i in range(33, 0, -1):
            self._post('theme', 'dark', i, browser=f'b{i}')
        stamps = json.loads(prefs_sync.FILE.read_text())['stamps']['theme']
        self.assertEqual(len(stamps), 32)
        self.assertNotIn('b1', stamps)
        self.assertEqual(stamps['b2'], [2, 'tab'])

    def test_drafts_and_seen_keep_their_per_item_merge(self):
        entry = {'text': 'new', 'at': 10}
        prefs_sync.save({'drafts': {'a': entry}, 'seen': {'a': 10}},
                        {'drafts': [12, 'tab'], 'seen': [12, 'tab']}, 'a')
        reply = prefs_sync.save({'drafts': {'a': {'text': 'old', 'at': 1}, 'b': entry}, 'seen': {'a': 1, 'b': 10}},
                                {'drafts': [1, 'tab'], 'seen': [1, 'tab']}, 'a')
        self.assertEqual(reply['prefs'], {'drafts': {'a': entry, 'b': entry}, 'seen': {'a': 10, 'b': 10}})
        self.assertEqual(reply['skipped'], [])

    def test_only_skipped_leaves_the_file_values_and_version_unchanged(self):
        self._post('theme', 'dark', 10)
        before = prefs_sync.FILE.read_bytes()
        version = prefs_sync.load()['version']
        reply = self._post('theme', 'light', 10)
        self.assertEqual(reply['skipped'], ['theme'])
        self.assertEqual(reply['version'], version)
        self.assertEqual(prefs_sync.FILE.read_bytes(), before)

    def test_equal_time_drafts_keep_the_later_stamp_in_either_arrival_order(self):
        at = time.time()
        earlier = {'text': 'earlier', 'at': at, 'stamp': [100, 'tab-a']}
        for text in ('new edit', ''):
            later = {'text': text, 'at': at, 'stamp': [101, 'tab-b']}
            for first, second in ((earlier, later), (later, earlier)):
                with self.subTest(text=text, first=first['stamp']):
                    prefs_sync.FILE.unlink(missing_ok=True)
                    saved = prefs_sync.save({'drafts': {'chat': first}}, {'drafts': first['stamp']}, 'browser')
                    reply = prefs_sync.save({'drafts': {'chat': second}}, {'drafts': second['stamp']}, 'browser')
                    self.assertEqual(reply['version'], saved['version'] + 1)
                    self.assertEqual(reply['skipped'], [])
                    self.assertEqual(reply['prefs']['drafts']['chat'], later)
                    self.assertEqual(prefs_sync.load()['prefs']['drafts']['chat'], later)

    def test_draft_refuses_an_invalid_per_item_stamp(self):
        for stamp in ([False, 'tab-a'], [10, None], [10, 'tab-a', 1]):
            with self.subTest(stamp=stamp):
                draft = {'text': 'draft', 'at': 10, 'stamp': stamp}
                with self.assertRaisesRegex(ValueError, r'^Invalid draft\.$'):
                    prefs_sync.merge_drafts({}, {'chat': draft})
                with self.assertRaisesRegex(ValueError, r'^Invalid preference: drafts\.$'):
                    prefs_sync.save({'drafts': {'chat': draft}})

    def test_equal_time_stamped_draft_beats_legacy_draft(self):
        prefs_sync.save({'drafts': {'chat': {'text': 'legacy', 'at': 10}}})
        draft = {'text': 'current', 'at': 10, 'stamp': [1, 'tab']}
        reply = prefs_sync.save({'drafts': {'chat': draft}})
        self.assertEqual(reply['prefs']['drafts']['chat'], draft)

    def test_sidebar_usage_hidden_syncs_and_validates(self):
        saved = prefs_sync.save({'sidebarUsageHidden': ['claude:7d Fable', 'gemini:5h']})
        self.assertEqual(saved['prefs']['sidebarUsageHidden'], ['claude:7d Fable', 'gemini:5h'])
        self.assertEqual(prefs_sync.load()['prefs']['sidebarUsageHidden'], ['claude:7d Fable', 'gemini:5h'])
        cleared = prefs_sync.save({'sidebarUsageHidden': []})
        self.assertEqual(cleared['prefs']['sidebarUsageHidden'], [])
        for bad in ('claude:7d', [''], [123], ['claude:7d', 'claude:7d'], ['x' * 129], [f'k{i}' for i in range(65)]):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, r'^Invalid preference: sidebarUsageHidden\.$'):
                    prefs_sync.save({'sidebarUsageHidden': bad})


if __name__ == '__main__':
    unittest.main()

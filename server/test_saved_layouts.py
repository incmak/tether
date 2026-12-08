import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import paths
import saved_layouts as store


def snap(panes=('%1', '%2', '%3'), desk='$1', **extra):
    panes = list(panes)
    return {'desk': desk, 'selected': panes[0], 'count': len(panes), 'stack': False, 'panes': panes, 'focus': 0,
            'guests': [], 'cols': {'3': [0.3, 0.6]}, 'row': 0.5, 'panels': {'cols': []}, **extra}


def tabs(panes=('%1', '%2', '%3')):
    return [{'pane': pane, 'name': 'tab %s' % pane, 'dir': '/srv/work', 'thread': 't' + pane[1:], 'session': '$1', 'agent': 'claude'} for pane in panes]


class SavedLayoutsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patcher = mock.patch.object(paths, 'CACHE', Path(folder.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def save(self, name='Review', panes=('%1', '%2', '%3'), **extra):
        return store.apply('save', {'name': name, 'snap': snap(panes), 'tabs': tabs(panes), **extra}, now=100)

    def test_save_open_rename_update_delete_restore(self):
        saved = self.save('  Review   trio ')
        layout = saved['layout']
        self.assertEqual(layout['name'], 'Review trio')
        self.assertTrue(store.ID.fullmatch(layout['id']))
        self.assertEqual(layout['tabs'][0], {'pane': '%1', 'name': 'tab %1', 'dir': '/srv/work', 'thread': 't1', 'session': '$1', 'agent': 'claude'})
        self.assertEqual(store.listing()['layouts'], [layout])

        store.apply('opened', {'id': layout['id']}, now=150)
        self.assertEqual(store.listing()['layouts'][0]['used'], 150)
        renamed = store.apply('rename', {'id': layout['id'], 'name': 'Ship'}, now=200)['layout']
        self.assertEqual((renamed['name'], renamed['updated']), ('Ship', 200))
        updated = store.apply('update', {'id': layout['id'], 'snap': snap(('%4', '%5')), 'tabs': tabs(('%4', '%5'))}, now=300)['layout']
        self.assertEqual(updated['snap']['panes'], ['%4', '%5'])
        self.assertEqual(updated['name'], 'Ship')

        deleted = store.apply('delete', {'id': layout['id']})
        self.assertEqual(deleted['layouts'], [])
        back = store.apply('restore', {'layout': deleted['layout']})
        self.assertEqual(back['layouts'], [deleted['layout']])
        # A second restore (two clicks on Undo) keeps one copy.
        self.assertEqual(len(store.apply('restore', {'layout': deleted['layout']})['layouts']), 1)

    def test_names_are_unique_without_case(self):
        first = self.save('Review')['layout']
        with self.assertRaises(store.LayoutError) as caught:
            self.save('review')
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.extra, {'existing': first['id']})
        # Save over it on purpose: the same id, the new tabs.
        replaced = self.save('REVIEW', panes=('%7',), replace=first['id'])
        self.assertEqual(replaced['layout']['id'], first['id'])
        self.assertEqual(replaced['layout']['snap']['panes'], ['%7'])
        self.assertEqual(len(replaced['layouts']), 1)
        other = self.save('Other')['layout']
        with self.assertRaises(store.LayoutError) as caught:
            store.apply('rename', {'id': other['id'], 'name': 'Review'})
        self.assertEqual(caught.exception.status, 409)
        # A rename that only changes case is not a clash with itself.
        self.assertEqual(store.apply('rename', {'id': other['id'], 'name': 'OTHER'})['layout']['name'], 'OTHER')

    def test_refuses_bad_input(self):
        bad = [
            {'name': '', 'snap': snap(), 'tabs': tabs()},
            {'name': 'x' * 61, 'snap': snap(), 'tabs': tabs()},
            {'name': 'a\x07b', 'snap': snap(), 'tabs': tabs()},
            {'name': 'A', 'snap': snap(('%1', '%2', '%3', '%4', '%5')), 'tabs': tabs(('%1', '%2', '%3', '%4', '%5'))},
            {'name': 'A', 'snap': {**snap(), 'count': 2}, 'tabs': tabs()},
            {'name': 'A', 'snap': {**snap(), 'selected': '%9'}, 'tabs': tabs()},
            {'name': 'A', 'snap': {**snap(), 'focus': 3}, 'tabs': tabs()},
            {'name': 'A', 'snap': {**snap(), 'desk': 'x'}, 'tabs': tabs()},
            {'name': 'A', 'snap': {**snap(), 'extra': 1}, 'tabs': tabs()},
            {'name': 'A', 'snap': snap(('%1', '%1')), 'tabs': tabs(('%1', '%1'))},
            {'name': 'A', 'snap': snap(('1',)), 'tabs': tabs(('1',))},
            {'name': 'A', 'snap': {**snap(), 'panels': {'cols': ['x' * 20000]}}, 'tabs': tabs()},
            {'name': 'A', 'snap': snap(), 'tabs': tabs()[:2]},
            {'name': 'A', 'snap': snap(), 'tabs': [{**tabs()[0], 'pane': '%2'}, *tabs()[1:]]},
            {'name': 'A', 'snap': snap(), 'tabs': [{**tabs()[0], 'secret': 'x'}, *tabs()[1:]]},
        ]
        for body in bad:
            with self.subTest(body=json.dumps(body)[:80]), self.assertRaises(store.LayoutError):
                store.apply('save', body)
        self.assertEqual(store.listing()['layouts'], [])
        with self.assertRaises(store.LayoutError) as caught:
            store.apply('rename', {'id': 'abcdefabcdef', 'name': 'x'})
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(store.LayoutError):
            store.apply('restore', {'layout': {'id': '../x', 'name': 'x', 'snap': snap(), 'tabs': tabs()}})

    def test_drops_bad_column_edges(self):
        saved = store.apply('save', {'name': 'A', 'snap': {**snap(), 'cols': {'3': [float('nan')], '2': [0.4], 'x': [1]}, 'row': 7}, 'tabs': tabs()})
        self.assertEqual(saved['layout']['snap']['cols'], {'2': [0.4]})
        self.assertNotIn('row', saved['layout']['snap'])

    def test_drops_stale_guests(self):
        # The page keeps a guest after another tab takes its slot or the tab closes (review of f1dd46b0).
        body = {'name': 'A', 'snap': {**snap(('%1', '%2')), 'guests': ['%9', '%2', '%2']}, 'tabs': tabs(('%1', '%2'))}
        saved = store.apply('save', body)['layout']
        self.assertEqual(saved['snap']['guests'], ['%2'])
        updated = store.apply('update', {'id': saved['id'], 'snap': {**snap(('%1', '%2')), 'guests': ['%7']}, 'tabs': tabs(('%1', '%2'))})
        self.assertEqual(updated['layout']['snap']['guests'], [])
        with self.assertRaises(store.LayoutError):
            store.apply('save', {**body, 'name': 'B', 'snap': {**body['snap'], 'guests': '%2'}})

    def test_replace_of_a_renamed_layout_says_why(self):
        made = self.save('Review')['layout']
        store.apply('rename', {'id': made['id'], 'name': 'Other'})
        with self.assertRaises(store.LayoutError) as caught:
            self.save('Review', replace=made['id'])
        self.assertEqual(caught.exception.status, 409)
        self.assertIn('renamed or deleted', str(caught.exception))

    def test_count_limit(self):
        with mock.patch.object(store, 'MAX_LAYOUTS', 2):
            self.save('A')
            self.save('B')
            with self.assertRaises(store.LayoutError):
                self.save('C')

    def test_recent_first_and_damaged_file(self):
        a = self.save('A')['layout']
        store.apply('save', {'name': 'B', 'snap': snap(), 'tabs': tabs()}, now=200)
        store.apply('opened', {'id': a['id']}, now=300)
        self.assertEqual([row['name'] for row in store.listing()['layouts']], ['A', 'B'])
        (paths.CACHE / 'saved-layouts.json').write_text('{not json')
        self.assertEqual(store.listing(), {'layouts': []})

    def test_routes(self):
        self.assertTrue(store.handles('/mobile/api/saved-layouts'))
        self.assertTrue(store.handles('/mobile/api/saved-layouts/save?x=1'))
        self.assertFalse(store.handles('/mobile/api/saved-layouts/drop'))
        replies = []
        handler = SimpleNamespace(path='/mobile/api/saved-layouts/save', respond=lambda status, body: replies.append((status, body)))
        store.serve(handler, {'name': 'A', 'snap': snap(), 'tabs': tabs()})
        store.serve(handler, {'name': 'a', 'snap': snap(), 'tabs': tabs()})
        self.assertEqual(replies[0][0], 200)
        self.assertEqual(replies[1][0], 409)
        self.assertEqual(replies[1][1]['existing'], replies[0][1]['layout']['id'])


if __name__ == '__main__':
    unittest.main()

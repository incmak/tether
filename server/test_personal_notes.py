"""Tests for personal_notes store and projects_api personal-notes routes."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import paths
import personal_notes
import projects_api


class FakeHandler:
    def __init__(self, path, body=None):
        self.path = path
        raw = json.dumps(body).encode('utf-8') if body is not None else b''
        self.headers = {'Content-Length': str(len(raw))}
        self.rfile = io.BytesIO(raw)
        self.status = None
        self.payload = None

    def respond(self, status, payload):
        self.status = status
        self.payload = payload


class PersonalNotesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.patcher = mock.patch.object(paths, 'TETHER', Path(self.tmp.name))
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_empty_listing_and_crud(self):
        empty = personal_notes.listing(now=1000)
        self.assertEqual(empty['items'], [])
        self.assertEqual(empty['deleted'], [])

        added = personal_notes.add('Renew domain', body='Check Cloudflare DNS', kind='later', pinned=True, now=1001)
        item = added['item']
        self.assertEqual(item['id'], 'N1')
        self.assertEqual(item['title'], 'Renew domain')
        self.assertEqual(item['body'], 'Check Cloudflare DNS')
        self.assertEqual(item['kind'], 'later')
        self.assertTrue(item['pinned'])
        self.assertFalse(item['done'])

        edited = personal_notes.edit('N1', {'title': 'Renew domain before Friday', 'kind': 'todo', 'link': {'pane': '%4', 'name': 'Ops', 'agent': 'claude'}}, now=1002)
        self.assertEqual(edited['item']['title'], 'Renew domain before Friday')
        self.assertEqual(edited['item']['kind'], 'todo')
        self.assertEqual(edited['item']['link']['pane'], '%4')

        toggled = personal_notes.toggle('N1', True, now=1003)
        self.assertTrue(toggled['item']['done'])
        self.assertEqual(toggled['item']['done_at'], 1003)

        removed = personal_notes.delete('N1', now=1004)
        self.assertEqual(removed['items'], [])
        self.assertEqual(len(removed['deleted']), 1)

        restored = personal_notes.restore('N1', now=1005)
        self.assertEqual(len(restored['items']), 1)
        self.assertEqual(restored['deleted'], [])

    def test_clear_done_and_validation(self):
        personal_notes.add('Open todo', kind='todo', now=2000)
        done_item = personal_notes.add('Finished note', kind='note', now=2001)['item']
        personal_notes.toggle(done_item['id'], True, now=2002)
        cleared = personal_notes.clear_done(now=2003)
        self.assertEqual(cleared['cleared_ids'], ['N2'])
        self.assertEqual([i['id'] for i in cleared['items']], ['N1'])
        self.assertEqual([i['id'] for i in cleared['deleted']], ['N2'])

        with self.assertRaises(ValueError):
            personal_notes.add('   ')
        with self.assertRaises(ValueError):
            personal_notes.add('Valid', kind='unknown')

    def test_size_limit_preserves_existing_notes_and_edit_conflict(self):
        old_del = personal_notes.add('Older deleted', body='keep in trash', kind='note', now=2990)['item']
        personal_notes.delete(old_del['id'], now=2995)
        first = personal_notes.add('Keep me', body='Important ' + 'a' * 120, kind='note', now=3000)['item']
        self.assertEqual(first['rev'], 1)
        with mock.patch.object(personal_notes, 'MAX_FILE_BYTES', 420):
            with self.assertRaises(personal_notes.ProjectError) as ctx:
                personal_notes.add('Too big', body='x' * 260, kind='note', now=3001)
            self.assertEqual(ctx.exception.status, 413)
            # Deleting the large active note shrinks notes.json without purging older deleted notes,
            # and frees space so a new add immediately succeeds.
            deleted = personal_notes.delete(first['id'], now=3002)
            self.assertEqual(deleted['items'], [])
            self.assertEqual({i['id'] for i in deleted['deleted']}, {first['id'], old_del['id']})
            replacement = personal_notes.add('Fits now', body='short', kind='todo', now=3003)['item']
            self.assertEqual(replacement['title'], 'Fits now')
        # Both previously deleted notes remain restorable.
        personal_notes.restore(old_del['id'], now=3004)
        personal_notes.restore(first['id'], now=3004)
        current = next(i for i in personal_notes.listing(now=3004)['items'] if i['id'] == first['id'])
        base_rev = current['rev']

        # Same-second edits with stale rev return 409 without overwriting newer details.
        personal_notes.edit(first['id'], {'body': 'Newer details', 'expected_rev': base_rev}, now=3005)
        with self.assertRaises(personal_notes.ProjectError) as ctx:
            personal_notes.edit(first['id'], {'title': 'Stale title', 'expected_rev': base_rev}, now=3005)
        self.assertEqual(ctx.exception.status, 409)
        after = next(i for i in personal_notes.listing(now=3005)['items'] if i['id'] == first['id'])
        self.assertEqual(after['title'], 'Keep me')
        self.assertEqual(after['body'], 'Newer details')

    def test_custom_categories_with_colors(self):
        cat = personal_notes.category_add('Finance', 'sage', now=4000)['category']
        self.assertEqual(cat, {'id': 'C1', 'name': 'Finance', 'color': 'sage'})
        with self.assertRaises(ValueError):
            personal_notes.category_add('finance', 'blue', now=4001)  # duplicate case-insensitive
        with self.assertRaises(ValueError):
            personal_notes.category_add('Ops', 'neon-pink', now=4001)  # invalid color

        item = personal_notes.add('File GST', kind='later', category='C1', now=4002)['item']
        self.assertEqual(item['category'], 'C1')

        edited_cat = personal_notes.category_edit('C1', name='Taxes & Finance', color='amber', now=4003)['category']
        self.assertEqual(edited_cat, {'id': 'C1', 'name': 'Taxes & Finance', 'color': 'amber'})

        after_del = personal_notes.category_delete('C1', now=4004)
        self.assertEqual(after_del['categories'], [])
        self.assertIsNone(after_del['items'][0]['category'])

    def test_api_routes(self):
        get_handler = FakeHandler('/mobile/api/projects/personal-notes')
        projects_api.get(get_handler)
        self.assertEqual(get_handler.status, 200)
        self.assertEqual(get_handler.payload['items'], [])

        post_handler = FakeHandler('/mobile/api/projects/personal-notes', {
            'action': 'add',
            'title': 'Call accountant',
            'body': 'Ask about Q4 filing',
            'kind': 'later',
        })
        projects_api.post(post_handler)
        self.assertEqual(post_handler.status, 200)
        self.assertEqual(post_handler.payload['item']['id'], 'N1')
        self.assertEqual(len(post_handler.payload['items']), 1)


if __name__ == '__main__':
    unittest.main()

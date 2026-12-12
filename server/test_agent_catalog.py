"""Agent catalog tests: real agy model lists, quota windows and sign-in states from mocked adapters."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import unittest
from unittest.mock import patch

import agent_catalog as catalog
import antigravity_models


FIXTURES = Path(__file__).parent / 'fixtures'
NOW = 1_000_000


def rows(path):
    return [dict(zip(('id', 'label'), line.split('\t'))) for line in path.read_text().splitlines()]


VERTEX = rows(FIXTURES / 'antigravity_1.5.26_models/vertex.txt')
GOOGLE = rows(FIXTURES / 'antigravity_1.5.25_models/google_starter.txt')
CLAUDE = {'latest': {'launch': 'fable', 'slug': 'claude-fable-5-2'}, 'models': [
    {'slug': 'claude-fable-5-2', 'launch': 'fable', 'name': 'Fable 5.2', 'efforts': ['low', 'high'], 'access': 'ok'},
    {'slug': 'claude-mythos-1', 'launch': 'claude-mythos-1', 'name': 'Mythos 1', 'efforts': [], 'access': 'no-access'}]}
CODEX = {'latest': {'launch': 'gpt-a'}, 'models': [{'slug': 'gpt-a', 'name': 'GPT A', 'efforts': ['low', 'ultra']},
                                                   {'slug': 'gpt-b', 'name': 'GPT B', 'efforts': ['high']}]}


class GroupAgyTests(unittest.TestCase):
    def test_real_vertex_list_groups_by_label_and_keeps_every_id(self):
        models = catalog.group_agy(VERTEX)
        by_id = {model['id']: model for model in models}
        self.assertEqual(by_id['gemini-4-neon']['efforts'], ['low', 'medium', 'high', 'xhigh'])
        self.assertEqual(by_id['gemini-4-neon']['launch']['xhigh'], 'gemini-4-neon-xhigh')
        self.assertEqual(by_id['gemini-4-carbon']['efforts'], ['low', 'medium', 'high'])
        # 3.5 Flash (High) has no effort in its ID; its siblings do.
        self.assertEqual(by_id['gemini-3.5-flash']['launch'],
                         {'medium': 'gemini-3.5-flash-medium', 'high': 'gemini-3.5-flash', 'low': 'gemini-3.5-flash-low'})
        self.assertEqual(by_id['gemini-3.1-pro-low-thinking']['launch'], {'low': 'gemini-3.1-pro-low-thinking'})
        for lone in ('gemini-pro-orchestrator', 'gemini-3-flash-preview', 'gemini-3.1-flash-lite-preview'):
            self.assertEqual((by_id[lone]['efforts'], by_id[lone]['launch']), ([], {'': lone}))
        self.assertEqual(by_id['gemini-pro-orchestrator']['name'], 'Orchestrator')
        launched = sorted(model_id for model in models for model_id in model['launch'].values())
        self.assertEqual(launched, sorted(row['id'] for row in VERTEX))
        self.assertEqual(len(models), 12)
        self.assertEqual(models[0]['id'], 'gemini-4-carbon')  # agy's order

    def test_free_google_list_gives_one_model_with_the_same_id_as_on_vertex(self):
        self.assertEqual(catalog.group_agy(GOOGLE), [{
            'id': 'gemini-4-hydrogen', 'name': 'Gemini 4 Hydrogen', 'efforts': ['low', 'medium', 'high', 'xhigh'],
            'launch': {'high': 'gemini-4-hydrogen-high', 'xhigh': 'gemini-4-hydrogen-xhigh',
                       'medium': 'gemini-4-hydrogen-medium', 'low': 'gemini-4-hydrogen-low'}}])

    def test_an_effort_that_maps_to_two_ids_keeps_one_model_per_id(self):
        models = catalog.group_agy([{'id': 'gemini-x-high', 'label': 'Gemini X (High)'},
                                    {'id': 'gemini-x', 'label': 'Gemini X (High)'},
                                    {'id': 'gemini-x-low', 'label': 'Gemini X (Low)'}])
        self.assertEqual([(model['id'], model['efforts']) for model in models],
                         [('gemini-x-high', []), ('gemini-x', []), ('gemini-x-low', [])])

    def test_unknown_effort_word_is_a_model_of_its_own(self):
        self.assertEqual(catalog.group_agy([{'id': 'gemini-y-turbo', 'label': 'Gemini Y (Turbo)'}]),
                         [{'id': 'gemini-y-turbo', 'name': 'Gemini Y (Turbo)', 'efforts': [],
                           'launch': {'': 'gemini-y-turbo'}}])


class UsedUpTests(unittest.TestCase):
    def test_only_a_full_window_with_a_future_reset_counts(self):
        windows = [{'percent': 100, 'resets_at': NOW + 50}, {'percent': 100, 'resets_at': NOW + 90},
                   {'percent': 99, 'resets_at': NOW + 500}, {'percent': 100, 'resets_at': NOW - 1},
                   {'percent': 100, 'resets_at': None}, {'percent': True, 'resets_at': NOW + 900}, 'bad']
        self.assertEqual(catalog._used_up_until(windows, NOW), NOW + 90)
        self.assertIsNone(catalog._used_up_until(windows[2:], NOW))
        self.assertIsNone(catalog._used_up_until(None, NOW))


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.claude_account = {'email': 'a@example.test', 'plan': 'Max 20x'}
        self.codex_account = {'email': 'b@example.test', 'plan': 'Pro'}
        self.agy = {'provider': 'google', 'key_set': False, 'key_checked': False, 'agy_installed': True, 'hint': None}
        self.quota = {}
        self.lists = {None: (GOOGLE, False), 'vertex': (VERTEX, False)}
        self.enterContext(patch.object(catalog.model_catalog, 'claude', side_effect=lambda: CLAUDE))
        self.enterContext(patch.object(catalog.model_catalog, 'codex', side_effect=lambda: CODEX))
        self.enterContext(patch.object(catalog.accounts, 'claude', side_effect=lambda: self.claude_account))
        self.enterContext(patch.object(catalog.accounts, 'codex', side_effect=lambda: self.codex_account))
        self.enterContext(patch.object(catalog.codex_provider, 'chosen', return_value='plan'))
        self.readiness = self.enterContext(patch.object(catalog.codex_provider, 'readiness',
                                                        return_value=(True, None, 'gpt-b')))
        self.enterContext(patch.object(catalog.shutil, 'which', return_value='/bin/true'))
        self.enterContext(patch.object(catalog.antigravity_provider, 'status', side_effect=lambda: self.agy))
        self.vertex = self.enterContext(patch.object(catalog.antigravity_provider, 'vertex_ready', return_value=True))
        self.enterContext(patch.object(catalog.antigravity, 'account_quota', side_effect=lambda: {'quota': self.quota}))
        self.enterContext(patch.object(catalog, '_google_email', return_value='c@example.test'))
        self.state = self.enterContext(patch.object(antigravity_models, 'state',
                                                    side_effect=lambda credential: self.lists[credential]))

    def signins(self, usage=None):
        result = catalog.build(usage, now=NOW)
        self.assertEqual([agent['id'] for agent in result['agents']], list(catalog.AGENTS))
        return {(agent['id'], signin['id']): signin for agent in result['agents'] for signin in agent['signins']}

    def test_every_sign_in_has_the_same_row_shape(self):
        signins = self.signins()
        self.assertEqual(list(signins), [('claude', 'plan'), ('codex', 'plan'), ('codex', 'foundry'),
                                         ('antigravity', 'google'), ('antigravity', 'gemini-key'),
                                         ('antigravity', 'vertex')])
        keys = set(catalog._signin('x', 'x', paid=False, current=False, status='ready'))
        model_keys = set(catalog._model('m', 'M', []))
        for signin in signins.values():
            self.assertEqual(set(signin), keys)
            for model in signin['models']:
                self.assertEqual(set(model), model_keys)
        self.assertEqual({key for key, signin in signins.items() if signin['paid']},
                         {('codex', 'foundry'), ('antigravity', 'gemini-key'), ('antigravity', 'vertex')})
        self.assertEqual({key for key, signin in signins.items() if signin['current']},
                         {('claude', 'plan'), ('codex', 'plan'), ('antigravity', 'google')})

    def test_claude_models_keep_the_probe_result_and_launch_alias(self):
        signin = self.signins()[('claude', 'plan')]
        self.assertEqual((signin['status'], signin['default_model'], signin['account']['plan']),
                         ('ready', 'claude-fable-5-2', 'Max 20x'))
        # The ID is the slug that the advisor and reviewer stores keep; launch keeps the alias.
        self.assertEqual([(model['id'], model['access']) for model in signin['models']],
                         [('claude-fable-5-2', 'ok'), ('claude-mythos-1', 'no-access')])
        self.assertEqual(signin['models'][0]['launch'], {'low': 'fable', 'high': 'fable'})
        self.assertEqual(signin['models'][1]['launch'], {'': 'claude-mythos-1'})

    def test_full_plan_windows_mark_the_sign_in_and_its_models_used_up(self):
        usage = {'claude': {'windows': [{'label': '7d', 'percent': 100, 'resets_at': NOW + 60}]},
                 'codex': {'windows': [{'label': '5h', 'percent': 40, 'resets_at': NOW + 60}]}}
        signins = self.signins(usage)
        claude = signins[('claude', 'plan')]
        self.assertEqual((claude['status'], claude['used_up_until']), ('used-up', NOW + 60))
        self.assertTrue(all(model['used_up_until'] == NOW + 60 for model in claude['models']))
        self.assertEqual(signins[('codex', 'plan')]['status'], 'ready')

    def test_signed_out_accounts(self):
        self.claude_account = self.codex_account = None
        signins = self.signins()
        for key in (('claude', 'plan'), ('codex', 'plan')):
            self.assertEqual(signins[key]['status'], 'signed-out')
            self.assertIn('Plan usage', signins[key]['hint'])

    def test_foundry_lists_its_profile_model_with_the_plan_efforts_or_says_why_not(self):
        foundry = self.signins()[('codex', 'foundry')]
        self.assertEqual((foundry['status'], foundry['default_model']), ('ready', 'gpt-b'))
        self.assertEqual([(model['id'], model['name'], model['efforts']) for model in foundry['models']],
                         [('gpt-b', 'GPT B', ['high'])])
        self.readiness.return_value = (False, 'Foundry is not set up on the server yet.', None)
        foundry = self.signins()[('codex', 'foundry')]
        self.assertEqual((foundry['status'], foundry['models'], foundry['hint']),
                         ('not-set-up', [], 'Foundry is not set up on the server yet.'))

    def test_agy_lists_come_from_agy_per_sign_in(self):
        signins = self.signins()
        self.assertEqual([model['id'] for model in signins[('antigravity', 'google')]['models']], ['gemini-4-hydrogen'])
        self.assertEqual(len(signins[('antigravity', 'vertex')]['models']), 12)
        self.assertEqual(signins[('antigravity', 'gemini-key')]['status'], 'not-set-up')
        self.assertEqual([call.args[0] for call in self.state.call_args_list], [None, 'vertex'])
        # After a plan upgrade agy lists more models; the catalog shows them with no code change.
        self.lists[None] = (VERTEX[:8], False)
        names = [model['name'] for model in self.signins()[('antigravity', 'google')]['models']]
        self.assertEqual(names, ['Gemini 4 Carbon', 'Gemini 4 Neon', 'Gemini 4 Hydrogen'])

    def test_agy_quota_marks_only_the_models_it_names(self):
        self.lists[None] = (VERTEX[:14], False)
        self.quota = {'gemini-argon-wtu-weekly': {'remaining_fraction': 0, 'reset_time': '1970-01-12T13:47:00Z'},
                      'gemini-5h': {'remaining_fraction': 0.5, 'reset_time': '1970-01-12T13:47:00Z'},
                      'gemini-weekly': {'remaining_fraction': 0, 'reset_time': '1970-01-01T00:00:01Z'}}
        google = self.signins()[('antigravity', 'google')]
        used = {model['id']: model['used_up_until'] for model in google['models']}
        self.assertEqual(used, {'gemini-4-carbon': None, 'gemini-4-neon': None, 'gemini-4-hydrogen': None,
                                'gemini-4-argon': 1_000_020})
        self.assertEqual(google['status'], 'ready')
        self.quota['gemini-weekly']['reset_time'] = '1970-01-12T13:48:00Z'
        google = self.signins()[('antigravity', 'google')]
        self.assertEqual((google['status'], google['used_up_until']), ('used-up', 1_000_080))

    def test_paid_lists_are_kept_apart_and_missing_setups_say_why(self):
        self.agy.update(provider='gemini', key_set=True)
        self.lists['gemini-key'] = (GOOGLE[:1], True)
        self.vertex.return_value = False
        signins = self.signins()
        key = signins[('antigravity', 'gemini-key')]
        self.assertEqual((key['status'], key['current'], key['loading']), ('ready', True, True))
        self.assertFalse(signins[('antigravity', 'google')]['current'])
        vertex = signins[('antigravity', 'vertex')]
        self.assertEqual((vertex['status'], vertex['models']), ('not-set-up', []))
        self.assertIn('GOOGLE_APPLICATION_CREDENTIALS', vertex['hint'])

    def test_agy_not_installed_or_signed_out(self):
        self.agy['agy_installed'] = False
        signins = self.signins()
        for name in ('google', 'gemini-key', 'vertex'):
            self.assertEqual(signins[('antigravity', name)]['status'], 'not-set-up')
        self.state.assert_not_called()
        self.agy['agy_installed'] = True
        with patch.object(catalog, '_google_email', return_value=None):
            google = self.signins()[('antigravity', 'google')]
        self.assertEqual((google['status'], google['models']), ('signed-out', []))

    def test_route(self):
        self.assertTrue(catalog.handles('/mobile/api/agent-catalog?x=1'))
        self.assertFalse(catalog.handles('/mobile/api/agent-catalogs'))

    def test_agy_default_model_error_and_recheck_post(self):
        import io
        import json
        signins = self.signins()
        self.assertEqual(signins[('antigravity', 'google')]['default_model'], 'gemini-4-hydrogen')
        self.assertEqual(signins[('antigravity', 'vertex')]['default_model'], 'gemini-4-carbon')
        self.lists[None] = ([], False)
        with (patch.object(antigravity_models, '_source', return_value=('google:abc:1', ['agy', 'models'], None)),
              patch.dict(antigravity_models._failed, {'google:abc:1': 'agy models exited with code 1.'}, clear=True)):
            google = self.signins()[('antigravity', 'google')]
        self.assertEqual(google['error'], 'agy models exited with code 1.')

        class FakeHandler:
            def __init__(self, body):
                raw = json.dumps(body).encode()
                self.headers = {'Content-Length': str(len(raw))}
                self.rfile = io.BytesIO(raw)
                self.status = self.body = None

            def respond(self, status, body):
                self.status, self.body = status, body

        with patch.object(catalog, 'recheck') as recheck:
            handler = FakeHandler({'action': 'recheck'})
            catalog.post(handler, lambda: None)
        self.assertEqual(handler.status, 200)
        recheck.assert_called_once_with()
        bad = FakeHandler({'action': 'other'})
        catalog.post(bad, lambda: None)
        self.assertEqual(bad.status, 400)


if __name__ == '__main__':
    unittest.main()

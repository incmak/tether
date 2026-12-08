"""Role store (B1203 2b): the old stores stay the source; roles.json adds sign-ins, paid switches and limits."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import advisor
import antigravity_models
import approval
import autonomy
import codex_level
import codex_provider
import model_catalog
import paths
import prefs_sync
import roles

CODEX_MODELS = [{'slug': 'gpt-a', 'name': 'GPT A', 'efforts': ['low', 'high']}]
CLAUDE = {'latest': {'launch': 'fable', 'slug': 'claude-fable-5-2', 'name': 'Fable 5.2'},
          'models': [{'slug': 'claude-fable-5-2', 'launch': 'fable', 'name': 'Fable 5.2', 'efforts': ['high'],
                      'access': 'ok'}]}
AGY_ROWS = [{'id': 'gemini-4-neon-high', 'label': 'Gemini 4 Neon (High)'},
            {'id': 'gemini-4-neon-low', 'label': 'Gemini 4 Neon (Low)'}]


class Handler:
    def __init__(self, body):
        raw = json.dumps(body).encode()
        self.path = roles.PATH
        self.headers = {'Content-Length': str(len(raw))}
        self.rfile = io.BytesIO(raw)
        self.status = self.body = None

    def respond(self, status, body):
        self.status, self.body = status, body


def choice(agent='codex', signin='auto', model='auto', effort='auto', paid=False, **extra):
    return {'agent': agent, 'signin': signin, 'model': model, 'effort': effort, 'paid': paid, **extra}


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ('CONFIG', 'CACHE', 'TETHER', 'CODEX', 'CLAUDE', 'HOME'):
            self.enterContext(patch.object(paths, name, self.root / name.lower()))
        self.enterContext(patch.object(prefs_sync, 'FILE', self.root / 'cache' / 'prefs.json'))
        self.enterContext(patch.object(model_catalog, 'claude', return_value=CLAUDE))
        self.enterContext(patch.object(model_catalog, 'codex', return_value={'latest': None, 'models': CODEX_MODELS}))
        self.enterContext(patch.object(codex_level, 'models', return_value=CODEX_MODELS))
        self.enterContext(patch.object(codex_provider, 'readiness', return_value=(True, None, 'gpt-a')))
        self.agy = self.enterContext(patch.object(antigravity_models, 'state', return_value=(AGY_ROWS, False)))
        self.audit = self.enterContext(patch.object(roles.audit, 'record'))

    def write(self, name, value):
        target = paths.CONFIG / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(value) if not isinstance(value, str) else value, encoding='utf-8')


class ReadTests(Base):
    def test_defaults_match_the_old_stores_and_paid_is_off(self):
        state = roles.read()
        self.assertEqual(list(state['roles']), list(roles.ROLES))
        self.assertEqual(state['roles']['new-tabs'], choice('last'))
        self.assertEqual(state['roles']['test'], choice('auto'))
        self.assertEqual(state['roles']['background'], choice('auto'))
        self.assertEqual(state['roles']['advisor'], choice('claude', model='latest', effort='high'))
        self.assertEqual(state['roles']['second'], choice('codex', model='latest', effort='high'))
        self.assertEqual(state['roles']['critical'], choice('auto'))
        self.assertEqual(state['roles']['lane'], choice('codex', fast=False, level=codex_level.resolve()['global']))
        self.assertFalse(any(role['paid'] for role in state['roles'].values()))
        self.assertEqual(state['routes'], {route: {'limit': True, 'usd': 10.0} for route in roles.ROUTES})
        self.assertEqual(set(state['routes']), {'codex:foundry', 'antigravity:gemini-key', 'antigravity:vertex'})
        self.assertIs(state['limit_enforced'], False)
        self.assertFalse((paths.CONFIG / 'roles.json').exists())

    def test_old_stores_are_the_source(self):
        self.write('advisor.json', {'version': 2, 'main': {'agent': 'codex', 'model': 'gpt-a', 'effort': 'high'},
                                    'second': {'agent': 'claude', 'model': 'latest', 'effort': 'medium'}})
        self.write('reviewers.json', {tier: {'agent': 'claude' if tier == 'critical' else 'auto', 'model': 'auto',
                                             'effort': 'high' if tier == 'critical' else 'auto'}
                                      for tier in autonomy.TIERS})
        self.write('codex-run.json', {'model': 'gpt-a', 'effort': 'low', 'fast': True})
        prefs_sync.save({'mainModel': 'none'})
        state = roles.read()['roles']
        self.assertEqual(state['advisor'], choice('codex', model='gpt-a', effort='high'))
        self.assertEqual(state['second'], choice('claude', model='latest', effort='medium'))
        self.assertEqual(state['critical'], choice('claude', effort='high'))
        self.assertEqual((state['lane']['model'], state['lane']['effort'], state['lane']['fast']), ('gpt-a', 'low', True))
        self.assertEqual(state['background']['agent'], 'none')

    def test_a_bad_roles_file_reads_as_defaults_and_stays_on_disk(self):
        for text in ('{x', '[]', json.dumps({'roles': [], 'routes': 'x'}),
                     json.dumps({'roles': {'advisor': {'agent': 'codex', 'signin': 'nope', 'paid': 'yes'}},
                                 'routes': {'codex:foundry': {'limit': 'x', 'usd': -5}}})):
            with self.subTest(text=text):
                self.write('roles.json', text)
                state = roles.read()
                self.assertEqual(state['roles']['advisor']['signin'], 'auto')
                self.assertFalse(state['roles']['advisor']['paid'])
                self.assertEqual(state['routes']['codex:foundry'], {'limit': True, 'usd': 10.0})
                self.assertEqual((paths.CONFIG / 'roles.json').read_text(), text)

    def test_a_read_never_runs_an_agent(self):
        with patch.object(antigravity_models, '_source', side_effect=AssertionError('agent run')):
            roles.read()
        self.agy.assert_not_called()

    def test_new_tabs_last_means_claude_for_tabs_tether_starts(self):
        self.assertEqual(roles.read()['roles']['new-tabs']['agent'], 'last')
        self.assertEqual(roles.resolve_agent('new-tabs'), 'claude')
        roles.set_role('new-tabs', choice('codex'))
        self.assertEqual(roles.resolve_agent('new-tabs'), 'codex')
        self.assertEqual(roles.resolve_agent('critical'), 'auto')


class WriteTests(Base):
    def test_sign_in_binds_to_its_agent(self):
        roles.set_role('advisor', choice('codex', 'foundry', 'latest', 'high', paid=True))
        self.assertEqual(roles.read()['roles']['advisor'], choice('codex', 'foundry', 'latest', 'high', paid=True))
        # The old endpoint saves Claude: the Foundry sign-in no longer applies, and paid stays on.
        autonomy._save_advisor({'main': {'agent': 'claude', 'model': 'latest', 'effort': 'high'},
                                'second': {'agent': 'codex', 'model': 'latest', 'effort': 'high'}})
        self.assertEqual(roles.read()['roles']['advisor'], choice('claude', 'auto', 'latest', 'high', paid=True))

    def test_old_endpoint_writes_keep_the_paid_switch(self):
        roles.set_role('critical', choice('codex', 'foundry', paid=True))
        handler = Handler({'reviewers': {tier: {'agent': 'codex', 'model': 'auto', 'effort': 'high'}
                                         for tier in autonomy.TIERS}})
        handler.path = autonomy.PATH
        autonomy.post(handler)
        self.assertEqual(handler.status, 200, handler.body)
        self.assertEqual(roles.read()['roles']['critical'], choice('codex', 'foundry', effort='high', paid=True))
        self.assertFalse(roles.read()['roles']['normal']['paid'])

    def test_writes_go_to_the_old_store_and_its_hook_text(self):
        roles.set_role('normal', choice('claude', model='claude-fable-5-2', effort='high'))
        self.assertEqual(autonomy.read_reviewers()['normal'], {'agent': 'claude', 'model': 'claude-fable-5-2',
                                                               'effort': 'high'})
        self.assertIn('The user set the Normal reviewer: Claude, model claude-fable-5-2, effort high.',
                      autonomy.reviewer_rules(autonomy.read_reviewers()))
        roles.set_role('second', choice('none', model='latest', effort='auto'))
        self.assertEqual(advisor.read()['second'], advisor.OFF)
        roles.set_role('lane', choice('codex', model='gpt-a', effort='high', fast=False))
        self.assertEqual(codex_level.read_run(), {'model': 'gpt-a', 'effort': 'high', 'fast': False})
        roles.set_role('background', choice('none'))
        self.assertEqual(prefs_sync.load()['prefs']['mainModel'], 'none')

    def test_old_store_checks_still_refuse(self):
        with self.assertRaises(roles.RoleError) as caught:
            roles.set_role('advisor', choice('none', model='latest', effort='auto'))
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(roles.RoleError):
            roles.set_role('critical', choice('codex', model='gpt-z'))
        self.assertFalse((paths.CONFIG / 'roles.json').exists())

    def test_antigravity_waits_for_phase_3_on_review_and_advice(self):
        for role in ('advisor', 'second', 'critical', 'normal', 'light', 'lane', 'background'):
            with self.subTest(role=role), self.assertRaises(roles.RoleError):
                roles.set_role(role, choice('antigravity', **({'fast': False} if role == 'lane' else {})))
        roles.set_role('test', choice('antigravity', 'vertex', 'gemini-4-neon', 'low'))
        self.assertEqual(roles.read()['roles']['test'], choice('antigravity', 'vertex', 'gemini-4-neon', 'low'))
        self.agy.assert_called_with('vertex')

    def test_own_roles_check_against_their_own_agent(self):
        bad = [choice('antigravity', 'vertex', 'gemini-9'), choice('antigravity', 'google', 'gemini-4-neon', 'max'),
               choice('codex', 'vertex'), choice('claude', model='claude-mythos-9', effort='high'),
               choice('codex', 'foundry', 'gpt-b'), choice('last', model='gpt-a'), choice('nobody')]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(roles.RoleError):
                roles.set_role('new-tabs', value)
        roles.set_role('new-tabs', choice('claude', 'plan', 'claude-fable-5-2', 'high'))
        roles.set_role('new-tabs', choice('codex', 'foundry', 'gpt-a', 'high'))

    def test_a_loading_agy_list_refuses_with_409_and_keeps_the_old_choice(self):
        self.agy.return_value = ([], True)
        with self.assertRaises(roles.RoleError) as caught:
            roles.set_role('test', choice('antigravity', 'google', 'gemini-4-neon', 'low'))
        self.assertEqual(caught.exception.status, 409)
        roles.set_role('test', choice('antigravity', 'google'))
        self.assertEqual(roles.read()['roles']['test']['agent'], 'antigravity')

    def test_limits(self):
        roles.set_route('antigravity:vertex', False, 25)
        self.assertEqual(roles.read()['routes']['antigravity:vertex'], {'limit': False, 'usd': 25.0})
        for route, limit, usd in (('claude:plan', True, 10), ('codex:foundry', 'on', 10), ('codex:foundry', True, 0),
                                  ('codex:foundry', True, float('nan')), ('codex:foundry', True, 5000),
                                  ('codex:foundry', True, True)):
            with self.subTest(route=route, limit=limit, usd=usd), self.assertRaises(roles.RoleError):
                roles.set_route(route, limit, usd)


class PostTests(Base):
    def post(self, body):
        handler = Handler(body)
        roles.post(handler)
        return handler

    def test_turning_paid_on_needs_a_passkey(self):
        with patch.object(approval, 'require', side_effect=approval.ApprovalError(403, approval.NO_PASSKEY)) as asked:
            handler = self.post({'role': 'critical', 'choice': choice('codex', 'foundry', paid=True)})
        self.assertEqual(handler.status, 403)
        self.assertEqual(asked.call_args.args[1], 'spend-raise')
        self.assertFalse(roles.read()['roles']['critical']['paid'])
        with patch.object(approval, 'require') as asked:
            self.assertEqual(self.post({'role': 'critical', 'choice': choice('codex', 'foundry', paid=True),
                                        'approval': {'challenge_id': 'x'}}).status, 200)
        self.assertTrue(roles.read()['roles']['critical']['paid'])
        # Turning paid off, or saving it on again, needs no passkey.
        with patch.object(approval, 'require', side_effect=AssertionError('asked')):
            self.assertEqual(self.post({'role': 'critical', 'choice': choice('codex', 'foundry', 'gpt-a', paid=True)})
                             .status, 200)
            self.assertEqual(self.post({'role': 'critical', 'choice': choice('codex', paid=False)}).status, 200)

    def test_raising_a_limit_needs_a_passkey_and_lowering_does_not(self):
        with patch.object(approval, 'require', side_effect=approval.ApprovalError(403, approval.APPROVE)):
            for body in ({'route': 'codex:foundry', 'limit': False, 'usd': 10},
                         {'route': 'codex:foundry', 'limit': True, 'usd': 11}):
                with self.subTest(body=body):
                    self.assertEqual(self.post(body).status, 403)
        with patch.object(approval, 'require', side_effect=AssertionError('asked')):
            self.assertEqual(self.post({'route': 'codex:foundry', 'limit': True, 'usd': 4}).status, 200)
        self.assertEqual(roles.read()['routes']['codex:foundry'], {'limit': True, 'usd': 4.0})

    def test_bad_bodies(self):
        for body, status in (({'role': 'boss', 'choice': choice()}, 404), ({'role': 'test'}, 400),
                             ({'route': 'x:y', 'limit': True, 'usd': 1}, 404), ([], 400)):
            with self.subTest(body=body):
                self.assertEqual(self.post(body).status, status)

    def test_spend_raise_is_a_passkey_action(self):
        self.assertIn('spend-raise', approval.ACTIONS)


if __name__ == '__main__':
    unittest.main()

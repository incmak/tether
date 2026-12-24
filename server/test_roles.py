"""Role store (B1203 2b): the old stores stay the source; roles.json adds sign-ins, paid switches and limits."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from datetime import datetime, timezone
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
        self.assertEqual(state['roles']['test'], choice('same'))
        self.assertEqual(state['roles']['background'], choice('auto'))
        self.assertEqual(state['roles']['advisor'], choice('claude', model='latest', effort='high'))
        self.assertEqual(state['roles']['second'], choice('codex', model='latest', effort='high'))
        self.assertEqual(state['roles']['critical'], choice('auto'))
        self.assertEqual(state['roles']['lane'], choice('codex', fast=False, level=codex_level.resolve()['global']))
        self.assertFalse(any(role['paid'] for role in state['roles'].values()))
        self.assertEqual(state['routes'], {route: {'limit': True, 'usd': 10.0} for route in roles.ROUTES})
        self.assertEqual(set(state['routes']), {'codex:foundry', 'antigravity:gemini-key', 'antigravity:vertex'})
        self.assertIs(state['limit_enforced'], True)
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
        roles.set_role('advisor', choice('codex', 'foundry', 'latest', 'high', paid=True))
        handler = Handler({'advisor': {'main': {'agent': 'codex', 'model': 'latest', 'effort': 'low'},
                                       'second': {'agent': 'claude', 'model': 'latest', 'effort': 'high'}}})
        handler.path = autonomy.PATH
        autonomy.post(handler)
        self.assertEqual(handler.status, 200, handler.body)
        self.assertEqual(roles.read()['roles']['advisor'], choice('codex', 'foundry', 'latest', 'low', paid=True))
        self.assertFalse(roles.read()['roles']['second']['paid'])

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

    def test_old_store_checks_still_refuse_and_advisor_off_clears_second_atomically(self):
        # Default state has advisor=claude and second=codex; turning advisor off clears second in the same write.
        roles.set_role('advisor', choice('none', model='latest', effort='auto'))
        state = roles.read()['roles']
        self.assertEqual(state['advisor']['agent'], 'none')
        self.assertEqual(state['second']['agent'], 'none')
        self.assertEqual(advisor.read()['main'], advisor.OFF)
        self.assertEqual(advisor.read()['second'], advisor.OFF)
        # Turning second on while advisor is off is still refused.
        with self.assertRaises(roles.RoleError) as caught:
            roles.set_role('second', choice('codex', model='latest', effort='high'))
        self.assertEqual(caught.exception.status, 400)
        # Turning advisor back on then restoring second succeeds.
        roles.set_role('advisor', choice('claude', 'plan', 'latest', 'high'))
        roles.set_role('second', choice('codex', 'plan', 'latest', 'high'))
        self.assertEqual(roles.read()['roles']['second']['agent'], 'codex')
        with self.assertRaises(roles.RoleError):
            roles.set_role('critical', choice('codex', model='gpt-z'))

    def test_unlaunchable_paid_signins_are_refused_and_reported(self):
        # Paid sign-ins cannot launch for reviewer tiers, and Vertex cannot launch outside test tabs.
        disabled = roles.read()['disabled_signins']
        for tier in autonomy.TIERS:
            self.assertIn('antigravity:vertex', disabled[tier])
            self.assertIn('antigravity:gemini-key', disabled[tier])
            self.assertIn('codex:foundry', disabled[tier])
            for agent, signin in (('antigravity', 'vertex'), ('antigravity', 'gemini-key'), ('codex', 'foundry')):
                with self.subTest(tier=tier, agent=agent, signin=signin), self.assertRaises(roles.RoleError) as caught:
                    roles.set_role(tier, choice(agent, signin, paid=True))
                self.assertEqual(caught.exception.status, 400)
        for role in ('new-tabs', 'advisor', 'second'):
            self.assertIn('antigravity:vertex', disabled[role])
            with self.subTest(role=role), self.assertRaises(roles.RoleError) as caught:
                roles.set_role(role, choice('antigravity', 'vertex', paid=True))
            self.assertEqual(caught.exception.status, 400)
            self.assertIn('only for test tabs', str(caught.exception))
        # Test role still allows Vertex, and advisor still allows Foundry / Gemini API key.
        roles.set_role('test', choice('antigravity', 'vertex', 'gemini-4-neon', 'low', paid=True))
        self.assertEqual(roles.read()['roles']['test']['signin'], 'vertex')
        roles.set_role('advisor', choice('codex', 'foundry', 'latest', 'high', paid=True))
        self.assertEqual(roles.read()['roles']['advisor']['signin'], 'foundry')

    def test_antigravity_works_on_review_and_advice_and_is_refused_on_background(self):
        # Background jobs refuse antigravity with the safe-headless reason and expose it in disabled_agents.
        self.assertNotIn('antigravity', roles.AGENTS['background'])
        self.assertEqual(roles.read()['disabled_agents']['background']['antigravity'], roles.BACKGROUND_AGY_DISABLED)
        with self.assertRaises(roles.RoleError) as bg_err:
            roles.set_role('background', choice('antigravity'))
        self.assertEqual(bg_err.exception.status, 400)
        self.assertEqual(str(bg_err.exception), roles.BACKGROUND_AGY_DISABLED)
        self.assertEqual(roles.read()['roles']['background']['agent'], 'auto')
        for role in ('advisor', 'second', 'critical', 'normal', 'light'):
            with self.subTest(role=role):
                roles.set_role(role, choice('antigravity', 'google', 'gemini-4-neon', 'high'))
                self.assertEqual(roles.read()['roles'][role], choice('antigravity', 'google', 'gemini-4-neon', 'high'))
        # Model validation uses the chosen sign-in and refuses invalid efforts or loading lists with 409.
        with self.assertRaises(roles.RoleError) as bad_effort:
            roles.set_role('critical', choice('antigravity', 'google', 'gemini-4-neon', 'max'))
        self.assertEqual(bad_effort.exception.status, 400)
        self.agy.return_value = ([], True)
        with self.assertRaises(roles.RoleError) as loading:
            roles.set_role('advisor', choice('antigravity', 'google', 'gemini-4-neon', 'low'))
        self.assertEqual(loading.exception.status, 409)
        self.agy.return_value = (AGY_ROWS, False)
        roles.set_role('test', choice('antigravity', 'vertex', 'gemini-4-neon', 'low'))
        self.assertEqual(roles.read()['roles']['test'], choice('antigravity', 'vertex', 'gemini-4-neon', 'low'))
        self.agy.assert_called_with('vertex')

    def test_the_lane_takes_antigravity_and_keeps_the_codex_options(self):
        roles.set_role('lane', choice('codex', model='gpt-a', effort='high', fast=True))
        with patch.object(antigravity_models, 'models', return_value=AGY_ROWS):
            roles.set_role('lane', choice('antigravity', 'google', 'gemini-4-neon', 'high', fast=False))
        lane = roles.read()['roles']['lane']
        self.assertEqual((lane['agent'], lane['signin'], lane['model'], lane['effort'], lane['fast']),
                         ('antigravity', 'google', 'gemini-4-neon', 'high', False))
        self.assertIn('--signin google --model gemini-4-neon-high ', codex_level.rules({'level': 3, 'source': 'global'}))
        self.assertEqual(codex_level.read_run(), {'model': 'gpt-a', 'effort': 'high', 'fast': True})
        for value in (choice('antigravity', 'gemini-key', fast=False), choice('antigravity', 'vertex', fast=False),
                      choice('antigravity', 'google', 'gemini-9', fast=False), choice('claude', fast=False),
                      choice('antigravity', 'auto', fast=False), choice('antigravity', 'google', fast='yes')):
            with self.subTest(value=value), self.assertRaises(roles.RoleError):
                roles.set_role('lane', value)
        roles.set_role('lane', choice('codex', model='gpt-a', effort='low', fast=False))
        self.assertIn('codex-lane', codex_level.rules({'level': 3, 'source': 'global'}))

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
            handler = self.post({'role': 'advisor', 'choice': choice('codex', 'foundry', 'latest', 'high', paid=True)})
        self.assertEqual(handler.status, 403)
        self.assertEqual(asked.call_args.args[1], 'spend-raise')
        self.assertFalse(roles.read()['roles']['advisor']['paid'])
        with patch.object(approval, 'require') as asked:
            self.assertEqual(self.post({'role': 'advisor', 'choice': choice('codex', 'foundry', 'latest', 'high', paid=True),
                                        'approval': {'challenge_id': 'x'}}).status, 200)
        self.assertTrue(roles.read()['roles']['advisor']['paid'])
        # Turning paid off, or saving it on again, needs no passkey.
        with patch.object(approval, 'require', side_effect=AssertionError('asked')):
            self.assertEqual(self.post({'role': 'advisor', 'choice': choice('codex', 'foundry', 'gpt-a', 'high', paid=True)})
                             .status, 200)
            self.assertEqual(self.post({'role': 'advisor', 'choice': choice('codex', 'plan', 'latest', 'high', paid=False)}).status, 200)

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


class TodayOnlyTests(PostTests):
    """B1250: a raise for today only. It needs the passkey, it ends at midnight (Tether time), and it never becomes
    an every-day limit without the passkey."""
    VERTEX = 'antigravity:vertex'

    def setUp(self):
        super().setUp()
        import tether_zone
        self.enterContext(patch.object(tether_zone, 'name', return_value='Asia/Kolkata'))

    def body(self, usd, scope='today', limit=True):
        return {'route': self.VERTEX, 'limit': limit, 'usd': usd, 'scope': scope}

    def approved(self, body):
        with patch.object(approval, 'require') as asked:
            self.assertEqual(self.post(dict(body, approval={'challenge_id': 'x'})).status, 200)
        asked.assert_called_once()
        return asked

    def refused(self, body):
        with patch.object(approval, 'require', side_effect=approval.ApprovalError(403, approval.APPROVE)) as asked:
            self.assertEqual(self.post(body).status, 403)
        return asked

    def free(self, body):
        with patch.object(approval, 'require', side_effect=AssertionError('asked')):
            handler = self.post(body)
        self.assertEqual(handler.status, 200, handler.body)
        return handler

    def test_a_today_only_raise_needs_the_passkey_and_signs_its_scope(self):
        asked = self.refused(self.body(35))
        self.assertEqual(asked.call_args.args[1:3], ('spend-raise', self.body(35)))
        self.assertEqual(roles.read()['routes'][self.VERTEX], {'limit': True, 'usd': 10.0})
        self.refused(self.body(10, limit=False))
        asked = self.approved(self.body(35))
        self.assertEqual(asked.call_args.args[2]['scope'], 'today')
        self.assertEqual(roles.read()['routes'][self.VERTEX],
                         {'limit': True, 'usd': 35.0, 'every_day': {'limit': True, 'usd': 10.0}})

    def test_a_today_only_limit_ends_at_local_midnight(self):
        evening = datetime(2026, 12, 9, 18, tzinfo=timezone.utc).timestamp()  # 23:30 in Kolkata
        roles.set_route(self.VERTEX, True, 35, 'today', evening)
        self.assertEqual(roles.read(evening)['routes'][self.VERTEX]['usd'], 35.0)
        self.assertEqual(roles.read(evening + 1799)['routes'][self.VERTEX]['usd'], 35.0)
        self.assertEqual(roles.read(evening + 1800)['routes'][self.VERTEX], {'limit': True, 'usd': 10.0})
        # The old row stays on disk until the next write of the route; a read never rewrites it.
        self.assertIn('today', json.loads(roles.path().read_text())['routes'][self.VERTEX])

    def test_an_every_day_write_needs_the_passkey_above_the_every_day_limit(self):
        self.approved(self.body(35))
        # $30 every day is less than today's $35, but more than the $10 that comes back at midnight.
        self.refused(self.body(30, 'every-day'))
        self.refused({'route': self.VERTEX, 'limit': True, 'usd': 30})
        self.assertEqual(roles.read()['routes'][self.VERTEX]['usd'], 35.0)
        # Back to the every-day limit now: a lower limit, no passkey. The today-only raise ends.
        self.free(self.body(10, 'every-day'))
        self.assertEqual(roles.read()['routes'][self.VERTEX], {'limit': True, 'usd': 10.0})
        self.assertNotIn('today', json.loads(roles.path().read_text())['routes'][self.VERTEX])

    def test_lowering_for_today_is_free_and_going_back_up_needs_the_passkey(self):
        self.free(self.body(5))
        self.assertEqual(roles.read()['routes'][self.VERTEX],
                         {'limit': True, 'usd': 5.0, 'every_day': {'limit': True, 'usd': 10.0}})
        self.refused(self.body(10, 'every-day'))
        self.refused(self.body(8))
        self.free(self.body(4))
        self.free(self.body(4, limit=True))

    def test_a_scope_the_server_does_not_know_is_refused(self):
        for scope in ('tomorrow', None, 1):
            with self.subTest(scope=scope):
                self.assertEqual(self.post(self.body(5, scope)).status, 400)
        self.assertEqual(self.post(dict(self.body(5), until=0)).status, 400)


if __name__ == '__main__':
    unittest.main()

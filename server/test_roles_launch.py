"""Agent-neutral launch (B1203 2c): the paid gate, the per-launch sign-in, role picks and the pinned Vertex test path."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import time
import unittest
from unittest.mock import patch

import agent_catalog
import agent_tabs
import antigravity_provider
import codex_provider
import delegate
import paths
import roles
from test_roles import Base, Handler, approval, choice

THREAD = '0f8fad5b-d9cb-469f-a165-70867728950e'


def full(until):
    return {'windows': [{'percent': 100, 'resets_at': until}]}


class LaunchBase(Base):
    def setUp(self):
        super().setUp()
        self.chosen = self.enterContext(patch.object(codex_provider, 'chosen', return_value='plan'))
        self.agy_choice = self.enterContext(patch.object(antigravity_provider, '_choice', return_value=('google', False)))
        self.usage = {}
        self.sent = []
        roles.configure(usage=lambda: self.usage, notify=lambda title, body: self.sent.append((title, body)))
        self.addCleanup(roles.configure)
        cache = paths.HOME / '.codex' / 'models_cache.json'
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({'models': [{'slug': 'gpt-a', 'display_name': 'GPT A', 'visibility': 'list'}]}))

    def foundry_on(self, role='new-tabs', paid=True):
        roles.set_role(role, choice('codex', 'foundry', paid=paid))


class PaidGateTests(LaunchBase):
    def test_free_sign_ins_pass_and_paid_ones_need_the_role_switch(self):
        self.assertTrue(roles.paid_allowed('new-tabs', 'codex', 'plan'))
        self.assertTrue(roles.paid_allowed(None, 'claude', 'plan'))
        self.assertFalse(roles.paid_allowed('new-tabs', 'codex', 'foundry'))
        self.foundry_on(paid=False)
        self.assertFalse(roles.paid_allowed('new-tabs', 'codex', 'foundry'))
        self.foundry_on()
        self.assertTrue(roles.paid_allowed('new-tabs', 'codex', 'foundry'))
        # The switch belongs to one role: another role, no role or an unknown one stays off.
        for role in ('test', None, 'boss'):
            self.assertFalse(roles.paid_allowed(role, 'codex', 'foundry'))
        self.assertFalse(roles.paid_allowed('test', 'antigravity', antigravity_provider.VERTEX))

    def test_the_plan_usage_choice_is_mak_s_own_choice(self):
        self.chosen.return_value = 'foundry'
        self.assertTrue(roles.paid_allowed(None, 'codex', 'foundry'))
        self.assertFalse(roles.paid_allowed(None, 'antigravity', antigravity_provider.GEMINI_KEY))
        self.agy_choice.return_value = ('gemini', True)
        self.assertTrue(roles.paid_allowed(None, 'antigravity', antigravity_provider.GEMINI_KEY))
        self.assertFalse(roles.paid_allowed(None, 'antigravity', antigravity_provider.VERTEX))

    def test_check_signin(self):
        for agent, signin, role, review, message in (
                ('antigravity', 'foundry', 'new-tabs', None, 'does not belong'),
                ('antigravity', 'vertex', 'new-tabs', None, 'only for test tabs'),
                ('antigravity', 'vertex', 'test', None, 'paid is off for the test role'),
                ('antigravity', 'gemini-key', 'new-tabs', None, 'paid is off for the new-tabs role'),
                ('claude', 'foundry', 'new-tabs', None, 'does not belong'),
                ('codex', ['plan'], 'new-tabs', None, 'does not belong'),
                ('codex', 'foundry', 'new-tabs', None, 'paid is off for the new-tabs role'),
                ('codex', 'foundry', None, None, 'paid is off for the new-tabs role')):
            with self.subTest(agent=agent, signin=signin, role=role), self.assertRaisesRegex(ValueError, message):
                delegate._check_signin(agent, signin, role, review)
        delegate._check_signin('codex', 'plan', None, 'new')
        delegate._check_signin('antigravity', 'google', 'new-tabs', 'new')
        self.foundry_on()
        delegate._check_signin('codex', 'foundry', 'new-tabs', None)
        with self.assertRaisesRegex(ValueError, 'reviewer tab uses a free sign-in'):
            delegate._check_signin('codex', 'foundry', 'new-tabs', 'new')
        # Even if roles.json manually stores new-tabs on Vertex with paid on, ordinary tabs refuse Vertex,
        # and roles.set_role refuses saving it.
        with self.assertRaisesRegex(roles.RoleError, 'only for test tabs'):
            roles.set_role('new-tabs', choice('antigravity', antigravity_provider.VERTEX, paid=True))
        stored = roles._stored()
        stored['roles']['new-tabs'] = {'agent': 'antigravity', 'signin': antigravity_provider.VERTEX,
                                       'model': 'auto', 'effort': 'auto', 'paid': True}
        roles._write(stored)
        with self.assertRaisesRegex(ValueError, 'only for test tabs'):
            delegate._check_signin('antigravity', antigravity_provider.VERTEX, 'new-tabs', None)
        # Vertex passes only for the test role with its paid switch on, and never for reviewers.
        roles.set_role('test', choice('antigravity', antigravity_provider.VERTEX, paid=True))
        delegate._check_signin('antigravity', antigravity_provider.VERTEX, 'test', None)
        with self.assertRaisesRegex(ValueError, 'reviewer tab uses a free sign-in'):
            delegate._check_signin('antigravity', antigravity_provider.VERTEX, 'test', 'new')

    def test_validate_runs_the_gate(self):
        entry = {'id': '%1', 'thread': THREAD, 'agent': 'codex'}
        body = {'session': '%1', 'thread': THREAD, 'agent': 'codex', 'message': 'Task', 'signin': 'foundry',
                'launch_role': 'new-tabs'}
        with patch.object(delegate.sleep_state, 'check_thread'), patch.object(delegate, '_check_model'):
            with self.assertRaisesRegex(ValueError, 'paid sign-in'):
                delegate.validate(body, [entry])
            self.foundry_on()
            self.assertIs(delegate.validate(body, [entry]), entry)

    def test_start_checks_paid_again_and_maps_the_sign_in(self):
        self.chosen.return_value = 'foundry'
        self.assertIsNone(delegate._launch_profile('codex', {'signin': 'plan'}))
        self.chosen.return_value = 'plan'
        self.assertIsNone(delegate._launch_profile('codex', {}))
        self.assertIsNone(delegate._launch_profile('claude', {'signin': 'plan'}))
        body = {'signin': 'foundry', 'launch_role': 'new-tabs'}
        self.foundry_on()
        self.assertEqual(delegate._launch_profile('codex', body), codex_provider.PROFILE)
        # Mak turns paid off between validate and start: the launch under the send lock refuses.
        self.foundry_on(paid=False)
        with self.assertRaisesRegex(ValueError, 'paid'):
            delegate._launch_profile('codex', body)
        self.foundry_on()
        with patch.object(codex_provider, 'readiness', return_value=(False, 'Foundry has no key.', None)), \
                self.assertRaisesRegex(RuntimeError, 'no key'):
            delegate._launch_profile('codex', body)

    def test_browser_bodies_cannot_carry_a_sign_in_or_a_role(self):
        for key in ('signin', 'launch_role', 'credential'):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'Plan usage'):
                delegate.check_place({key: 'foundry'})


class SpendBindsTheRouteTests(LaunchBase):
    def post(self, body):
        handler = Handler(body)
        roles.post(handler)
        return handler

    def test_a_route_switch_with_paid_on_needs_the_passkey(self):
        """Review 1 finding 1: Mak approved Test = Antigravity on Vertex; Codex Foundry is another route."""
        for stored in (choice('antigravity', antigravity_provider.VERTEX, paid=True), choice('codex', 'plan', paid=True)):
            with self.subTest(stored=stored['signin']):
                roles.set_role('test', stored)
                with patch.object(approval, 'require', side_effect=approval.ApprovalError(403, approval.APPROVE)) as asked:
                    handler = self.post({'role': 'test', 'choice': choice('codex', 'foundry', paid=True)})
                self.assertEqual((handler.status, asked.call_args.args[1]), (403, 'spend-raise'))
                self.assertFalse(roles.paid_allowed('test', 'codex', 'foundry'))
                self.assertEqual(roles.read()['roles']['test']['signin'], stored['signin'])
        # The same route again, a model change on it, or paid off: no passkey.
        roles.set_role('test', choice('codex', 'foundry', paid=True))
        with patch.object(approval, 'require', side_effect=AssertionError('asked')):
            for body in (choice('codex', 'foundry', 'gpt-a', paid=True), choice('claude', paid=False)):
                self.assertEqual(self.post({'role': 'test', 'choice': body}).status, 200)

    def test_raising_the_amount_while_the_limit_is_off_needs_the_passkey(self):
        roles.set_route('codex:foundry', False, 10)
        with patch.object(approval, 'require', side_effect=approval.ApprovalError(403, approval.APPROVE)):
            self.assertEqual(self.post({'route': 'codex:foundry', 'limit': False, 'usd': 500}).status, 403)
        with patch.object(approval, 'require', side_effect=AssertionError('asked')):
            self.assertEqual(self.post({'route': 'codex:foundry', 'limit': True, 'usd': 10}).status, 200)
        self.assertEqual(roles.read()['routes']['codex:foundry'], {'limit': True, 'usd': 10.0})


class RoleModelsLaunchTests(LaunchBase):
    """Review 1 finding 3: a stored new-tabs or test model must be one the launch takes."""

    def test_latest_maps_to_the_catalog_model_and_foundry_to_its_profile(self):
        roles.set_role('new-tabs', choice('claude', model='latest'))
        self.assertEqual(roles.tether_tab()['model'], 'claude-fable-5-2')
        roles.set_role('new-tabs', choice('codex', 'foundry', 'gpt-a', paid=True))
        self.assertNotIn('model', roles.tether_tab())  # the Foundry profile names the model
        # The launch reads Codex's own model cache: a model the catalog keeps but Codex no longer lists is refused.
        (paths.HOME / '.codex' / 'models_cache.json').write_text(json.dumps({'models': []}))
        for role in ('new-tabs', 'test'):
            with self.subTest(role=role), self.assertRaisesRegex(roles.RoleError, 'New tabs cannot start'):
                roles.set_role(role, choice('codex', 'plan', 'gpt-a'))

    def test_every_model_a_new_tabs_write_accepts_passes_the_launch_check(self):
        entry = {'id': '%1', 'thread': THREAD, 'agent': 'claude'}
        for agent, signin, model, chosen in (('claude', 'auto', 'latest', 'plan'), ('claude', 'auto', 'opus', 'plan'),
                                              ('codex', 'plan', 'gpt-a', 'foundry'), ('codex', 'auto', 'latest', 'plan'),
                                              ('codex', 'foundry', 'gpt-a', 'plan')):
            with self.subTest(agent=agent, signin=signin, model=model, chosen=chosen):
                self.chosen.return_value = chosen
                roles.set_role('new-tabs', choice(agent, signin, model, paid=signin == 'foundry'))
                body = dict(roles.tether_tab(), session='%1', thread=THREAD, message='Task')
                with patch.object(delegate.sleep_state, 'check_thread'):
                    self.assertIs(delegate.validate(body, [entry]), entry)

    def test_same_takes_no_model(self):
        for model, effort in (('auto', 'xhigh'), ('gemini-4-neon', 'auto')):
            with self.subTest(model=model), self.assertRaises(roles.RoleError):
                roles.set_role('test', choice('same', model=model, effort=effort))


class UsedUpWindowsTests(LaunchBase):
    """Review 1 finding 2: a window for one model does not use up the sign-in."""

    def windows(self, until):
        return {'windows': [{'name': 'Current week (all models)', 'period': 'weekly', 'percent': 38, 'resets_at': until},
                            {'name': 'Current week (Fable)', 'period': 'weekly_scoped', 'percent': 100,
                             'resets_at': until}]}

    def test_a_model_window_marks_that_model_only(self):
        until = time.time() + 3600
        self.usage = {'claude': self.windows(until)}
        self.assertEqual(roles.pick('test', 'claude'), ('claude', None))
        self.assertEqual(roles.tether_tab()['agent'], 'claude')
        self.assertEqual(roles.auto_agent('normal', 'codex'), 'claude')
        self.assertEqual(self.sent, [])
        signin = agent_catalog.claude(self.usage, time.time())['signins'][0]
        self.assertNotEqual(signin['status'], 'used-up')
        self.assertIsNone(signin['used_up_until'])
        marks = {row['name']: row['used_up_until'] for row in signin['models']}
        self.assertEqual(marks['Fable 5.2'], until)
        self.assertTrue(all(value is None for name, value in marks.items() if name != 'Fable 5.2'))

    def test_account_windows_of_both_agents_still_count(self):
        until = time.time() + 3600
        for agent, window in (('claude', {'name': 'Current session', 'period': 'session'}),
                              ('codex', {'name': '5h limit', 'period': 'five_hour'}),
                              ('codex', {'name': '3h limit', 'period': None})):
            with self.subTest(agent=agent, period=window['period']):
                found = agent_catalog._used_up_until(
                    [dict(window, percent=100, resets_at=until)], time.time())
                self.assertEqual(found, until)

    def test_a_reset_time_that_moves_a_little_is_the_same_period(self):
        until = time.time() + 3600
        for shift in (0, 0.4, 3):
            self.usage = {'claude': full(until + shift)}
            roles.pick('new-tabs', 'claude')
        self.assertEqual(len(self.sent), 1)


class PickTests(LaunchBase):
    def test_defaults_keep_today(self):
        self.assertEqual(roles.pick('test', 'codex'), ('codex', None))
        self.assertEqual(roles.pick('new-tabs', 'codex'), ('claude', None))
        self.assertEqual(roles.tether_tab(), {'agent': 'claude', 'launch_role': 'new-tabs'})

    def test_used_up_route_uses_auto_and_tells_mak_once(self):
        until = time.time() + 3600
        self.usage = {'claude': full(until)}
        for _ in range(2):
            self.assertEqual(roles.pick('new-tabs', 'claude'), ('codex', None))
        self.assertEqual(len(self.sent), 1)
        self.assertIn('new-tabs role uses Auto', self.sent[0][1])
        self.audit.assert_called_once()
        # The marker is a file: a restart does not repeat the notice.
        roles.configure(usage=lambda: self.usage, notify=lambda title, body: self.sent.append((title, body)))
        roles.pick('new-tabs', 'claude')
        self.assertEqual(len(self.sent), 1)
        # A new used-up period is news again.
        self.usage = {'claude': full(until + 7200)}
        roles.pick('new-tabs', 'claude')
        self.assertEqual(len(self.sent), 2)

    def test_auto_takes_another_agent_and_skips_used_up_and_paid(self):
        self.assertEqual(roles.auto_agent('normal', 'codex'), 'claude')
        self.assertEqual(roles.auto_agent('normal', 'claude'), 'codex')
        self.chosen.return_value = 'foundry'  # Codex tabs run on Foundry: paid, so Auto skips Codex -> Antigravity
        self.assertEqual(roles.auto_agent('normal', 'claude'), 'antigravity')
        self.agy_choice.return_value = ('gemini', True)  # Antigravity on paid Gemini key: Auto skips it too
        with self.assertRaises(roles.RoleError) as caught:
            roles.auto_agent('normal', 'claude')
        self.assertEqual(caught.exception.status, 409)
        self.chosen.return_value = 'plan'
        self.agy_choice.return_value = ('google', False)
        self.usage = {'codex': full(time.time() + 60), 'gemini': full(time.time() + 60)}
        with self.assertRaises(roles.RoleError):
            roles.auto_agent('normal', 'claude')
        # When Gemini usage is not full, Auto picks Antigravity on free Google sign-in for both reviewers and test.
        self.usage = {'codex': full(time.time() + 60)}
        self.assertEqual(roles.auto_agent('normal', 'claude'), 'antigravity')
        self.assertEqual(roles.auto_agent('test', 'claude'), 'antigravity')
        self.agy_choice.return_value = ('gemini', True)
        with self.assertRaises(roles.RoleError):
            roles.auto_agent('test', 'claude')

    def test_old_reports_do_not_count_as_used_up(self):
        self.usage = {'claude': full(time.time() - 60)}
        self.assertEqual(roles.pick('new-tabs', 'codex'), ('claude', None))
        self.assertEqual(self.sent, [])

    def test_off_role_and_tether_tabs(self):
        roles.set_role('new-tabs', choice('antigravity', 'google', 'gemini-4-neon', 'high'))
        self.assertEqual(roles.tether_tab(), {'agent': 'antigravity', 'launch_role': 'new-tabs',
                                              'signin': 'google', 'model': 'gemini-4-neon-high'})
        roles.set_role('new-tabs', choice('codex', 'plan', 'gpt-a', 'high'))
        self.assertEqual(roles.tether_tab(), {'agent': 'codex', 'launch_role': 'new-tabs', 'signin': 'plan',
                                              'model': 'gpt-a', 'effort': 'high'})
        self.usage = {'codex': full(time.time() + 60), 'claude': full(time.time() + 60),
                      'gemini': full(time.time() + 60)}
        with self.assertRaisesRegex(ValueError, 'No agent is free'):
            roles.tether_tab()

    def test_read_shows_no_carried_over_vertex_route_and_round_trips(self):
        state = roles.read()
        self.assertEqual(state['carried_over'], [])
        self.assertFalse(state['roles']['test']['paid'])
        roles.set_role('test', state['roles']['test'])  # a read choice posts back unchanged


class StartRequestTests(LaunchBase):
    caller = {'id': '%1', 'agent': 'codex', 'thread': THREAD}

    def test_agent_test_tabs_on_antigravity_default_to_google_and_require_explicit_vertex(self):
        """Mak (2026-12-10): Antigravity test tabs use Google sign-in by default; Vertex runs only on --test --signin vertex."""
        for paid in (False, True):
            roles.set_role('test', choice('claude', paid=paid))
            request = agent_tabs._start_request({'agent': 'antigravity', 'test': True, 'message': 'x'}, self.caller)
            self.assertNotIn('credential', request)
            self.assertNotIn('signin', request)
            self.assertEqual((request['agent'], request['launch_role']), ('antigravity', 'test'))
            self.assertEqual(agent_tabs._test_mark(request, {'model': None}),
                             {'agent': 'antigravity', 'model': None, 'effort': None, 'cwd': None})
        # Explicit --test --signin google is allowed; explicit --test --signin vertex records signin='vertex'.
        google = agent_tabs._start_request({'agent': 'antigravity', 'test': True, 'signin': 'google', 'message': 'x'},
                                           self.caller)
        self.assertEqual(google['signin'], 'google')
        vertex = agent_tabs._start_request({'agent': 'antigravity', 'test': True, 'signin': 'vertex', 'message': 'x'},
                                           self.caller)
        self.assertEqual((vertex['signin'], vertex['launch_role']), ('vertex', 'test'))
        self.assertEqual(agent_tabs._test_mark(vertex, {})['signin'], 'vertex')
        # Non-test Antigravity starts use the Google / Plan-usage sign-in and refuse Vertex.
        request = agent_tabs._start_request({'agent': 'antigravity', 'message': 'x'}, self.caller)
        self.assertEqual((request['agent'], request['launch_role']), ('antigravity', 'new-tabs'))
        self.assertNotIn('credential', request)
        with self.assertRaisesRegex(ValueError, 'only for test tabs'):
            agent_tabs._start_request({'agent': 'antigravity', 'signin': 'vertex', 'message': 'x'}, self.caller)

    def test_the_server_sets_the_role(self):
        for body, role in (({'launch_role': 'advisor'}, 'new-tabs'), ({'test': True}, 'test'),
                           ({'role': 'advisor'}, 'advisor'), ({'role': 'second-advisor'}, 'second')):
            with self.subTest(body=body):
                request = agent_tabs._start_request(dict(body, agent='codex', message='x'), self.caller)
                self.assertEqual(request['launch_role'], role)

    def test_starts_without_an_agent(self):
        self.assertEqual(agent_tabs._start_request({'message': 'x'}, self.caller)['agent'], 'codex')
        self.assertEqual(agent_tabs._start_request({'test': True, 'message': 'x'}, self.caller)['agent'], 'codex')
        self.assertEqual(agent_tabs._start_request({'review': 'new', 'message': ''}, self.caller)['agent'], 'claude')
        roles.set_role('test', choice('antigravity'))
        request = agent_tabs._start_request({'test': True, 'message': 'x'}, self.caller)
        self.assertEqual((request['agent'], request['launch_role']), ('antigravity', 'test'))
        self.assertNotIn('signin', request)
        self.assertNotIn('credential', request)
        # A stored Test-role choice of Antigravity on Vertex moves to Google sign-in unless --signin vertex is asked.
        roles.set_role('test', choice('antigravity', antigravity_provider.VERTEX, paid=True))
        request = agent_tabs._start_request({'test': True, 'message': 'x'}, self.caller)
        self.assertEqual((request['agent'], request['signin']), ('antigravity', 'google'))
        self.assertNotIn('credential', request)
        explicit = agent_tabs._start_request({'test': True, 'signin': 'vertex', 'message': 'x'}, self.caller)
        self.assertEqual((explicit['agent'], explicit['signin']), ('antigravity', 'vertex'))

    def test_a_list_role_is_not_a_helper_role(self):
        request = agent_tabs._start_request({'role': ['advisor'], 'agent': 'codex', 'message': 'x'}, self.caller)
        self.assertEqual(request['launch_role'], 'new-tabs')

    def test_a_reviewer_with_a_model_and_no_agent_keeps_the_worker_agent(self):
        claude_caller = dict(self.caller, agent='claude')
        request = agent_tabs._start_request({'review': 'new', 'model': 'fable', 'message': ''}, claude_caller)
        self.assertEqual(request['agent'], 'claude')
        self.assertEqual(request['launch_role'], 'normal')
        self.assertEqual(agent_tabs._start_request({'review': 'new', 'message': ''}, claude_caller)['agent'], 'codex')
        # --reviews-me --agent antigravity (without --tier) resolves launch_role='normal' and honors the normal tier's choice.
        import antigravity_models
        roles.set_role('normal', choice('antigravity', 'google', 'gemini-4-neon', 'high'))
        with patch.object(antigravity_models, 'state',
                          return_value=([{'id': 'gemini-4-neon-high', 'label': 'Gemini 4 Neon (High)'}], False)):
            req = agent_tabs._start_request({'review': 'new', 'agent': 'antigravity', 'message': ''}, claude_caller)
        self.assertEqual((req['agent'], req['signin'], req['model'], req['launch_role']),
                         ('antigravity', 'google', 'gemini-4-neon-high', 'normal'))

    def test_test_mark_has_a_sign_in_only_when_given(self):
        request = agent_tabs._start_request({'test': True, 'agent': 'codex', 'message': 'x'}, self.caller)
        self.assertNotIn('signin', agent_tabs._test_mark(request, {}))
        request = agent_tabs._start_request({'test': True, 'agent': 'codex', 'signin': 'plan', 'message': 'x'},
                                            self.caller)
        self.assertEqual(agent_tabs._test_mark(request, {})['signin'], 'plan')

    def test_advisor_starts_use_the_role_sign_in(self):
        roles.set_role('advisor', choice('codex', 'foundry', 'gpt-a', 'high', paid=True))
        request = agent_tabs._start_request({'role': 'advisor', 'agent': 'codex', 'message': 'x'}, self.caller)
        self.assertEqual((request['signin'], request['launch_role']), ('foundry', 'advisor'))
        delegate._check_signin('codex', request['signin'], request['launch_role'], None)
        request = agent_tabs._start_request({'role': 'advisor', 'agent': 'claude', 'message': 'x'}, self.caller)
        self.assertNotIn('signin', request)

    def test_tier_reviewer_starts_use_the_role_store_including_antigravity(self):
        for tier in ('critical', 'normal', 'light'):
            with self.subTest(tier=tier):
                roles.set_role(tier, choice('antigravity', 'google', 'gemini-4-neon', 'high'))
                req = agent_tabs._start_request({'review': 'new', 'tier': tier, 'message': ''}, self.caller)
                self.assertEqual((req['agent'], req['signin'], req['model'], req['launch_role']),
                                 ('antigravity', 'google', 'gemini-4-neon-high', tier))
                self.assertNotIn('effort', req)
        roles.set_role('light', choice('none'))
        with self.assertRaisesRegex(ValueError, 'light reviewer role is off'):
            agent_tabs._start_request({'review': 'new', 'tier': 'light', 'message': ''}, self.caller)
        roles.set_role('critical', choice('antigravity', 'google', 'auto', 'high'))
        req = agent_tabs._start_request({'review': 'new', 'tier': 'critical', 'message': ''}, self.caller)
        self.assertEqual((req['agent'], req['signin'], req['effort'], req['launch_role']),
                         ('antigravity', 'google', 'high', 'critical'))
        self.assertNotIn('model', req)


class LowFindingsTests(LaunchBase):
    """B1224: the 2c round 2 low findings."""
    caller = {'id': '%1', 'agent': 'codex', 'thread': THREAD}

    def test_a_foundry_advisor_start_drops_the_model(self):
        roles.set_role('advisor', choice('codex', 'foundry', 'gpt-a', 'high', paid=True))
        body = {'role': 'advisor', 'agent': 'codex', 'model': 'gpt-a', 'message': 'x'}
        request = agent_tabs._start_request(body, self.caller)
        self.assertEqual(request['signin'], 'foundry')
        self.assertNotIn('model', request)
        delegate._check_signin('codex', request['signin'], request['launch_role'], None)
        roles.set_role('advisor', choice('codex', 'plan', 'gpt-a', 'high'))
        self.assertEqual(agent_tabs._start_request(body, self.caller)['model'], 'gpt-a')
        # The Plan-usage choice is Foundry: the same holds without a role sign-in.
        roles.set_role('advisor', choice('codex', 'auto', 'gpt-a', 'high'))
        self.chosen.return_value = 'foundry'
        self.assertNotIn('model', agent_tabs._start_request(body, self.caller))

    def test_a_role_model_whose_own_window_is_full_uses_auto(self):
        until = time.time() + 3600
        fable = {'name': 'Current week (Fable)', 'period': 'weekly_scoped', 'scope': 'model', 'percent': 100,
                 'resets_at': until}
        self.usage = {'claude': {'windows': [fable]}}
        roles.set_role('new-tabs', choice('claude'))
        self.assertEqual(roles.tether_tab(), {'agent': 'claude', 'launch_role': 'new-tabs'})  # no model named
        roles.set_role('new-tabs', choice('claude', model='latest', effort='high'))
        for _ in range(2):
            self.assertEqual(roles.tether_tab(), {'agent': 'codex', 'launch_role': 'new-tabs'})
        self.assertEqual(len(self.sent), 1)
        self.assertIn('Fable 5.2', self.sent[0][1])
        self.usage = {'claude': {'windows': [dict(fable, name='Current week (Opus)')]}}
        self.assertEqual(roles.tether_tab()['model'], 'claude-fable-5-2')

    def test_surface_and_unknown_windows_use_up_the_sign_in(self):
        until, now = time.time() + 3600, time.time()
        for window in ({'name': 'Current week (Claude Code)', 'period': 'weekly_scoped', 'scope': 'surface'},
                       {'name': 'Monthly limit', 'period': 'monthly', 'scope': None},
                       {'name': 'Current week', 'period': 'weekly_scoped'}):
            with self.subTest(window=window):
                windows = [dict(window, percent=100, resets_at=until)]
                self.assertEqual(agent_catalog._used_up_until(windows, now), until)
                self.assertIsNone(agent_catalog._used_up_until(windows, now, model='Fable 5.2'))
        for window in ({'name': 'Current week (Fable)', 'period': 'weekly_scoped', 'scope': 'model'},
                       {'name': 'Current week (Fable)', 'period': 'weekly_scoped'}):  # a report from before B1224
            with self.subTest(window=window):
                windows = [dict(window, percent=100, resets_at=until)]
                self.assertIsNone(agent_catalog._used_up_until(windows, now))
                self.assertEqual(agent_catalog._used_up_until(windows, now, model='Fable 5.2'), until)

    def test_the_test_role_model_and_effort_are_used_at_launch(self):
        roles.set_role('test', choice('codex', 'plan', 'gpt-a', 'high'))
        request = agent_tabs._start_request({'test': True, 'message': 'x'}, self.caller)
        self.assertEqual((request['model'], request['effort']), ('gpt-a', 'high'))
        self.assertEqual(agent_tabs._test_mark(request, {}),
                         {'agent': 'codex', 'model': 'gpt-a', 'effort': 'high', 'cwd': None, 'signin': 'plan'})
        # A model or effort the agent names wins, and a role for another agent adds nothing.
        request = agent_tabs._start_request({'test': True, 'effort': 'low', 'message': 'x'}, self.caller)
        self.assertEqual((request.get('model'), request['effort']), (None, 'low'))
        request = agent_tabs._start_request({'test': True, 'agent': 'claude', 'message': 'x'}, self.caller)
        self.assertNotIn('model', request)


if __name__ == '__main__':
    unittest.main()

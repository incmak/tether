"""Agent-neutral launch (B1203 2c): the paid gate, the per-launch sign-in, role picks and the pinned Vertex test path."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import time
import unittest
from unittest.mock import patch

import agent_tabs
import antigravity_provider
import codex_provider
import delegate
import roles
from test_roles import Base, choice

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
                ('antigravity', 'google', 'test', None, 'Vertex AI test tabs'),
                ('claude', 'foundry', 'new-tabs', None, 'does not belong'),
                ('codex', ['plan'], 'new-tabs', None, 'does not belong'),
                ('codex', 'foundry', 'new-tabs', None, 'paid is off for the new-tabs role'),
                ('codex', 'foundry', None, None, 'paid is off for the new-tabs role')):
            with self.subTest(agent=agent, signin=signin), self.assertRaisesRegex(ValueError, message):
                delegate._check_signin(agent, signin, role, review)
        delegate._check_signin('codex', 'plan', None, 'new')
        self.foundry_on()
        delegate._check_signin('codex', 'foundry', 'new-tabs', None)
        with self.assertRaisesRegex(ValueError, 'reviewer tab uses a free sign-in'):
            delegate._check_signin('codex', 'foundry', 'new-tabs', 'new')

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
        self.chosen.return_value = 'foundry'  # Codex tabs run on Foundry: paid, so Auto skips Codex
        with self.assertRaises(roles.RoleError) as caught:
            roles.auto_agent('normal', 'claude')
        self.assertEqual(caught.exception.status, 409)
        self.chosen.return_value = 'plan'
        self.usage = {'codex': full(time.time() + 60)}
        with self.assertRaises(roles.RoleError):
            roles.auto_agent('normal', 'claude')
        # Antigravity's agent route is Vertex (paid): Auto never picks it.
        with self.assertRaises(roles.RoleError):
            roles.auto_agent('test', 'claude')

    def test_old_reports_do_not_count_as_used_up(self):
        self.usage = {'claude': full(time.time() - 60)}
        self.assertEqual(roles.pick('new-tabs', 'codex'), ('claude', None))
        self.assertEqual(self.sent, [])

    def test_off_role_and_tether_tabs(self):
        roles.set_role('new-tabs', choice('antigravity'))
        self.assertEqual(roles.tether_tab()['agent'], 'claude')  # these tabs need review links
        roles.set_role('new-tabs', choice('codex', 'plan', 'gpt-a', 'high'))
        self.assertEqual(roles.tether_tab(), {'agent': 'codex', 'launch_role': 'new-tabs', 'signin': 'plan',
                                              'model': 'gpt-a', 'effort': 'high'})
        self.usage = {'codex': full(time.time() + 60), 'claude': full(time.time() + 60)}
        with self.assertRaisesRegex(ValueError, 'No agent is free'):
            roles.tether_tab()

    def test_read_shows_the_carried_over_route_and_round_trips(self):
        state = roles.read()
        self.assertEqual([row['route'] for row in state['carried_over']], ['antigravity:vertex'])
        self.assertFalse(state['roles']['test']['paid'])
        roles.set_role('test', state['roles']['test'])  # a read choice posts back unchanged


class StartRequestTests(LaunchBase):
    caller = {'id': '%1', 'agent': 'codex', 'thread': THREAD}

    def test_agent_test_tabs_on_antigravity_stay_on_vertex(self):
        """Pinned (item 8, carried over until Mak decides): the Test role's paid switch changes nothing here."""
        for paid in (False, True):
            roles.set_role('test', choice('claude', paid=paid))
            request = agent_tabs._start_request({'agent': 'antigravity', 'test': True, 'message': 'x'}, self.caller)
            self.assertEqual((request['credential'], request['launch_role']), (antigravity_provider.VERTEX, 'test'))
            self.assertEqual(agent_tabs._test_mark(request, {'model': None}),
                             {'agent': 'antigravity', 'model': None, 'effort': None, 'cwd': None})
        with self.assertRaisesRegex(ValueError, 'test'):
            agent_tabs._start_request({'agent': 'antigravity', 'message': 'x'}, self.caller)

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
        with self.assertRaisesRegex(ValueError, 'paid is off'):
            agent_tabs._start_request({'test': True, 'message': 'x'}, self.caller)
        roles.set_role('test', choice('antigravity', antigravity_provider.VERTEX, paid=True))
        request = agent_tabs._start_request({'test': True, 'message': 'x'}, self.caller)
        self.assertEqual((request['agent'], request['credential']), ('antigravity', antigravity_provider.VERTEX))
        self.assertNotIn('signin', request)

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


if __name__ == '__main__':
    unittest.main()

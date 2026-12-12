"""The cost guard (B1203 phase 3a): spend per paid route per Tether day, dated prices, and the pause at the limit."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import agent_tabs
import antigravity_provider
import auto_resume
import codex_provider
import delegate
import foundry_spend
import gemini_proxy
import paths
import restart_tab
import roles
import sleep_tabs
import spend_guard
import terminal_input
import undo


def stamp(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


class PriceTests(unittest.TestCase):
    def test_a_price_applies_from_its_own_day(self):
        before, after = stamp('2026-11-30T23:00:00'), stamp('2026-12-01T01:00:00')
        args = {'fresh': 1_000_000, 'cached': 0, 'output': 0, 'prompt': 1_000_000}
        self.assertEqual(spend_guard.gemini_cost(spend_guard.VERTEX_PRICES, 'gemini-4-carbon-high', before, **args), 2.0)
        self.assertEqual(spend_guard.gemini_cost(spend_guard.VERTEX_PRICES, 'gemini-4-carbon-high', after, **args), 4.0)

    def test_long_prompts_take_the_long_price_for_the_whole_request(self):
        at = stamp('2026-12-08T10:00:00')
        short = spend_guard.gemini_cost(spend_guard.VERTEX_PRICES, 'gemini-3.1-pro-preview', at,
                                        fresh=200_000, cached=0, output=1_000_000, prompt=200_000)
        long = spend_guard.gemini_cost(spend_guard.VERTEX_PRICES, 'gemini-3.1-pro-preview', at,
                                       fresh=200_001, cached=0, output=1_000_000, prompt=200_001)
        self.assertAlmostEqual(short, 0.4 + 12)
        self.assertAlmostEqual(long, 200_001 * 4 / 1e6 + 18)

    def test_names_match_exactly_and_an_unknown_model_has_no_price(self):
        at = stamp('2026-12-08T10:00:00')
        for model in ('gemini-4-neon-ultra', 'gemini-4', 'gemini-4-neon-high-x', 'gemini-pro-orchestrator', None):
            with self.subTest(model=model):
                self.assertIsNone(spend_guard.gemini_cost(spend_guard.VERTEX_PRICES, model, at,
                                                          fresh=1, cached=0, output=1, prompt=1))
        self.assertIsNone(spend_guard.gemini_cost(spend_guard.GEMINI_API_PRICES, 'gemini-3.7-flash-high', at,
                                                  fresh=1, cached=0, output=1, prompt=1))


class Folder(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CACHE', self.folder / 'cache'))
        self.enterContext(patch.object(paths, 'CONFIG', self.folder / 'config'))
        spend_guard._files.clear()
        self.now = stamp('2026-12-08T12:00:00')
        self.since = self.now - 6 * 3600


class CounterTests(Folder):
    def test_vertex_counts_transcript_rows_of_today_by_their_model(self):
        self.enterContext(patch.object(antigravity_provider, 'VERTEX_HOME', self.folder / 'vertex'))
        logs = self.folder / 'vertex/.gemini/antigravity-cli/brain/one/.system_generated/logs'
        logs.mkdir(parents=True)
        rows = [{'created_at': '2026-12-08T10:00:00Z', 'model': 'gemini-4-neon-high', 'input_tokens': 1_000_000,
                 'cache_read_tokens': 1_000_000, 'output_tokens': 100_000},
                {'created_at': '2026-12-07T10:00:00Z', 'model': 'gemini-4-neon-high', 'input_tokens': 9_000_000,
                 'output_tokens': 0},
                {'created_at': '2026-12-08T10:01:00Z', 'model': 'gemini-9-new', 'input_tokens': 5, 'output_tokens': 5},
                {'created_at': '2026-12-08T10:02:00Z', 'type': 'USER_INPUT'}]
        (logs / 'transcript_full.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows) + 'not json\n')
        state = spend_guard._vertex(self.since, self.now)
        self.assertAlmostEqual(state['usd'], 3 + 0.15 + 1.5)
        self.assertEqual((state['requests'], state['unpriced'], state['uncounted']), (2, ['gemini-9-new'], 0))

    def test_gemini_key_reads_the_proxy_ledger(self):
        ledger = spend_guard.gemini_ledger()
        ledger.mkdir(parents=True)
        at = stamp('2026-12-08T10:00:00')
        usage = {'promptTokenCount': 1_500_000, 'cachedContentTokenCount': 1_000_000, 'candidatesTokenCount': 50_000,
                 'thoughtsTokenCount': 50_000, 'toolUsePromptTokenCount': 500_000}
        lines = [gemini_proxy.ledger_line('gemini-4-neon-high', usage, at),
                 gemini_proxy.ledger_line('gemini-4-neon-high', None, at),
                 gemini_proxy.ledger_line('gemini-4-neon-high', usage, self.since - 1)]
        (ledger / '2026-12-08.jsonl').write_text(''.join(lines))
        state = spend_guard._gemini_key(self.since, self.now)
        # fresh 0.5M + tool 0.5M at $3, cached 1M at $0.15, candidates and thoughts 0.1M at $15
        self.assertAlmostEqual(state['usd'], 3 + 0.15 + 1.5)
        self.assertEqual((state['requests'], state['uncounted']), (2, 1))

    def test_foundry_prices_from_the_cache_and_never_fetches(self):
        root = self.folder / 'sessions'
        day = root / '2026/12/08'
        day.mkdir(parents=True)
        events = [json.dumps({'payload': {'model_provider': 'azure'}}),
                  json.dumps({'type': 'turn_context', 'payload': {'model': 'gpt-6.1-sol'}}),
                  json.dumps({'timestamp': '2026-12-08T10:00:00Z', 'payload': {'type': 'token_count', 'info': {
                      'total_token_usage': {'input_tokens': 3_000_000, 'cached_input_tokens': 1_000_000,
                                            'cache_write_input_tokens': 1_000_000, 'output_tokens': 1_000_000},
                      'last_token_usage': {'input_tokens': 10}}}})]
        (day / 'one.jsonl').write_text('\n'.join(events) + '\n')
        prices = self.folder / 'prices.json'
        table = {tier: {'input': 1.0, 'cached': 0.1, 'cache_write': 1.25, 'output': 8.0} for tier in ('short', 'long')}
        prices.write_text(json.dumps({'models': {'gpt-6.1-sol': {'at': self.now, 'prices': table}}}))
        with patch.object(foundry_spend, 'PRICES_FILE', prices), patch.object(foundry_spend, '_fetch_json') as fetch:
            state = spend_guard._foundry(self.since, self.now, root=root)
        fetch.assert_not_called()
        self.assertAlmostEqual(state['usd'], 1 + 0.1 + 1.25 + 8)
        self.assertEqual((state['requests'], state['unpriced'], state['prices']['read']), (1, [], '2026-12-08'))
        with patch.object(foundry_spend, 'PRICES_FILE', self.folder / 'missing.json'):
            self.assertEqual(spend_guard._foundry(self.since, self.now, root=root)['unpriced'], ['gpt-6.1-sol'])

    def test_rows_with_tokens_that_tether_cannot_read_are_uncounted_not_free(self):
        self.enterContext(patch.object(antigravity_provider, 'VERTEX_HOME', self.folder / 'vertex'))
        logs = self.folder / 'vertex/.gemini/antigravity-cli/brain/one/.system_generated/logs'
        logs.mkdir(parents=True)
        good = {'created_at': '2026-12-08T10:00:00Z', 'model': 'gemini-4-neon-high', 'input_tokens': 1_000_000,
                'cache_read_tokens': 0, 'output_tokens': 0}
        bad = [{k: v for k, v in good.items() if k != 'created_at'}, dict(good, created_at=self.now - 60),
               dict(good, input_tokens=1e6), dict(good, output_tokens='1000000'), dict(good, input_tokens=-1),
               dict(good, output_tokens=None)]
        zero = dict(good, input_tokens=0)  # a row with readable zero counts costs nothing
        (logs / 'transcript_full.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in [good, zero, *bad]))
        state = spend_guard._vertex(self.since, self.now)
        self.assertEqual((state['usd'], state['requests'], state['uncounted']), (3.0, 1 + len(bad), len(bad)))

        ledger = spend_guard.gemini_ledger()
        ledger.mkdir(parents=True)
        line = gemini_proxy.ledger_line('gemini-4-neon-high', {'promptTokenCount': 1_000_000}, self.now - 60)
        row = json.loads(line)
        broken = [line[:20] + '\n', json.dumps(dict(row, at='today')) + '\n',
                  json.dumps(dict(row, prompt=1e6)) + '\n', json.dumps({k: v for k, v in row.items() if k != 'at'}) + '\n']
        (ledger / '2026-12-08.jsonl').write_text(line + '\n' + ''.join(broken))
        state = spend_guard._gemini_key(self.since, self.now)
        self.assertEqual((state['usd'], state['requests'], state['uncounted']), (3.0, 5, 4))

    def test_foundry_reads_a_resumed_log_in_an_old_date_folder(self):
        root = self.folder / 'sessions'
        old = root / '2026/11/08'
        old.mkdir(parents=True)

        def count(at, total):
            return json.dumps({'timestamp': at, 'payload': {'type': 'token_count', 'info': {
                'total_token_usage': {'input_tokens': total, 'output_tokens': 0},
                'last_token_usage': {'input_tokens': 10}}}})
        events = [json.dumps({'payload': {'model_provider': 'azure'}}),
                  json.dumps({'type': 'turn_context', 'payload': {'model': 'gpt-6.1-sol'}}),
                  count('2026-11-08T10:00:00Z', 5_000_000), count('2026-12-08T10:00:00Z', 6_000_000),
                  count('not a time', 7_000_000)]
        log = old / 'one.jsonl'
        log.write_text('\n'.join(events) + '\n')
        os.utime(log, (self.now - 60, self.now - 60))
        stale = old / 'two.jsonl'  # not changed today: not read
        stale.write_text('\n'.join(events[:3]) + '\n')
        os.utime(stale, (self.since - 60, self.since - 60))
        prices = self.folder / 'prices.json'
        table = {tier: {'input': 1.0, 'cached': 0.1, 'cache_write': 1.25, 'output': 8.0} for tier in ('short', 'long')}
        prices.write_text(json.dumps({'models': {'gpt-6.1-sol': {'at': self.now, 'prices': table}}}))
        with patch.object(foundry_spend, 'PRICES_FILE', prices):
            state = spend_guard._foundry(self.since, self.now, root=root)
        self.assertEqual((state['usd'], state['requests'], state['uncounted']), (1.0, 2, 1))


class GuardTests(Folder):
    def setUp(self):
        super().setUp()
        self.counter = Mock(return_value=dict(spend_guard._blank(spend_guard.VERTEX_PRICES), usd=4.0))
        self.enterContext(patch.dict(spend_guard.COUNTERS, {spend_guard.VERTEX: self.counter}))
        self.notify = Mock()
        self.enterContext(patch.object(roles, '_NOTIFY', self.notify))

    def test_under_the_limit_passes(self):
        spend_guard.check(spend_guard.VERTEX, self.now)
        self.notify.assert_not_called()

    def test_at_the_limit_pauses_and_tells_mak_once_a_day(self):
        roles.set_route(spend_guard.VERTEX, True, 4)
        for _ in range(2):
            with self.assertRaisesRegex(spend_guard.Paused, r'Vertex AI reached its daily limit: \$4.00 of \$4 today'):
                spend_guard.check(spend_guard.VERTEX, self.now)
        self.notify.assert_called_once()
        self.assertEqual(self.notify.call_args.args[0], 'Vertex AI paused')
        with self.assertRaises(spend_guard.Paused):
            spend_guard.check(spend_guard.VERTEX, self.now + 86400)
        self.assertEqual(self.notify.call_count, 2)

    def test_with_the_limit_off_nothing_is_counted_and_the_row_says_no_cap(self):
        roles.set_route(spend_guard.VERTEX, False, 4)
        spend_guard.check(spend_guard.VERTEX, self.now)
        self.counter.assert_not_called()
        row = spend_guard.status(spend_guard.VERTEX, self.now)
        self.assertEqual((row['paused'], row['cap'], row['usd']), (False, 'No cap: the daily limit is off.', 4.0))
        roles.set_route(spend_guard.VERTEX, True, 4)
        row = spend_guard.status(spend_guard.VERTEX, self.now)
        self.assertEqual((row['paused'], row['cap']), (True, '$4 a day'))

    def test_unpriced_or_uncounted_spend_pauses_a_capped_route(self):
        for extra, text in (({'unpriced': ['gemini-9-new']}, 'gemini-9-new, which Tether has no price for'),
                            ({'uncounted': 2}, 'had no token usage that Tether can read')):
            with self.subTest(extra=extra):
                self.counter.return_value = dict(spend_guard._blank(spend_guard.VERTEX_PRICES), **extra)
                with self.assertRaisesRegex(spend_guard.Paused, text):
                    spend_guard.check(spend_guard.VERTEX, self.now)

    def test_a_broken_counter_pauses_a_capped_route(self):
        self.counter.side_effect = PermissionError('denied')
        with self.assertRaisesRegex(spend_guard.Paused, 'could not read the Vertex AI spend files'):
            spend_guard.check(spend_guard.VERTEX, self.now)

    def test_a_today_only_raise_ends_at_midnight_for_new_launches_only(self):
        self.counter.return_value = dict(spend_guard._blank(spend_guard.VERTEX_PRICES), usd=12.0)
        roles.set_route(spend_guard.VERTEX, True, 35, 'today', self.now)
        spend_guard.check(spend_guard.VERTEX, self.now)
        row = spend_guard.status(spend_guard.VERTEX, self.now)
        self.assertEqual((row['paused'], row['limit_usd'], row['every_day']), (False, 35.0, {'limit': True, 'usd': 10.0}))
        # Midnight: the every-day $10 is back. The counter starts a new day too, but this run spent $12 already.
        tomorrow = self.now + 86400
        with self.assertRaisesRegex(spend_guard.Paused, r'\$12.00 of \$10 today. New paid launches'):
            spend_guard.check(spend_guard.VERTEX, tomorrow)
        row = spend_guard.status(spend_guard.VERTEX, tomorrow)
        self.assertEqual((row['paused'], row['limit_usd'], row['every_day']), (True, 10.0, None))

    def test_after_a_raise_the_new_limit_tells_mak_again(self):
        roles.set_route(spend_guard.VERTEX, True, 4)
        with self.assertRaises(spend_guard.Paused):
            spend_guard.check(spend_guard.VERTEX, self.now)
        roles.set_route(spend_guard.VERTEX, True, 5, 'today', self.now)
        spend_guard.check(spend_guard.VERTEX, self.now)
        self.counter.return_value = dict(spend_guard._blank(spend_guard.VERTEX_PRICES), usd=5.0)
        for _ in range(2):
            with self.assertRaises(spend_guard.Paused):
                spend_guard.check(spend_guard.VERTEX, self.now)
        self.assertEqual(self.notify.call_count, 2)
        self.assertEqual(self.notify.call_args.kwargs, {'go': 'spend-limits'})

    def test_the_row_says_when_the_spend_is_not_whole_also_with_the_limit_off(self):
        roles.set_route(spend_guard.VERTEX, False, 4)
        self.counter.return_value = dict(spend_guard._blank(spend_guard.VERTEX_PRICES), unpriced=['gemini-9-new'])
        row = spend_guard.status(spend_guard.VERTEX, self.now)
        self.assertFalse(row['paused'])
        self.assertIn('gemini-9-new, which Tether has no price for', row['unknown'])
        self.assertEqual(row['name'], 'Vertex AI')

    def test_a_failed_push_still_refuses(self):
        roles.set_route(spend_guard.VERTEX, True, 1)
        self.notify.side_effect = OSError('push failed')
        with self.assertRaises(spend_guard.Paused):
            spend_guard.check(spend_guard.VERTEX, self.now)

    def test_running_tabs_map_to_their_route(self):
        for entry, route in (({'agent': 'codex', 'codex_profile': 'foundry'}, spend_guard.FOUNDRY),
                             ({'agent': 'codex', 'codex_profile': None}, None),
                             ({'agent': 'antigravity', 'agy_credential': 'vertex'}, spend_guard.VERTEX),
                             ({'agent': 'antigravity', 'agy_credential': 'gemini-key'}, spend_guard.GEMINI_KEY),
                             ({'agent': 'antigravity', 'agy_credential': None}, None),
                             ({'agent': 'claude'}, None)):
            with self.subTest(entry=entry):
                self.assertEqual(spend_guard.entry_route(entry), route)

    def test_the_roles_read_carries_a_spend_row_per_route_and_the_limit_is_enforced(self):
        handler = Mock()
        with patch.object(spend_guard, 'spend', side_effect=lambda route, now=None: dict(
                spend_guard._blank(), day='2026-12-08')):
            roles.get(handler)
        body = handler.respond.call_args.args[1]
        self.assertTrue(body['limit_enforced'])
        self.assertEqual(set(body['spend']), set(roles.ROUTES))
        self.assertEqual(body['spend'][spend_guard.FOUNDRY]['cap'], '$10 a day')


class DayBoundaryTests(Folder):
    """The Tether day is local; ledger files and session folders are dated otherwise. Kolkata: the day of 8 Dec
    starts at 2026-12-07T18:30Z, so a row at 20:00Z on 7 Dec counts for 8 Dec and a row at 18:00Z does not."""

    def setUp(self):
        super().setUp()
        import tether_zone
        self.enterContext(patch.object(tether_zone, 'name', return_value='Asia/Kolkata'))
        self.now = stamp('2026-12-08T03:00:00')
        self.before, self.inside = '2026-12-07T18:00:00Z', '2026-12-07T20:00:00Z'

    def test_the_day_starts_at_local_midnight(self):
        self.assertEqual(spend_guard.today(self.now), (stamp('2026-12-07T18:30:00'), '2026-12-08'))

    def test_the_ledger_reads_the_utc_file_of_yesterday(self):
        ledger = spend_guard.gemini_ledger()
        ledger.mkdir(parents=True)
        usage = {'promptTokenCount': 1_000_000}
        (ledger / '2026-12-07.jsonl').write_text(
            gemini_proxy.ledger_line('gemini-4-neon-high', usage, stamp(self.before[:-1]))
            + gemini_proxy.ledger_line('gemini-4-neon-high', usage, stamp(self.inside[:-1])))
        state = spend_guard.spend(spend_guard.GEMINI_KEY, self.now)
        self.assertEqual((state['day'], state['requests'], state['usd']), ('2026-12-08', 1, 3.0))

    def test_a_vertex_transcript_that_started_yesterday(self):
        self.enterContext(patch.object(antigravity_provider, 'VERTEX_HOME', self.folder / 'vertex'))
        logs = self.folder / 'vertex/.gemini/antigravity-cli/brain/one/.system_generated/logs'
        logs.mkdir(parents=True)
        rows = [{'created_at': at, 'model': 'gemini-4-neon-high', 'input_tokens': 1_000_000, 'output_tokens': 0}
                for at in ('2026-12-06T10:00:00Z', self.before, self.inside)]
        (logs / 'transcript_full.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
        state = spend_guard.spend(spend_guard.VERTEX, self.now)
        self.assertEqual((state['requests'], state['usd']), (1, 3.0))

    def test_a_codex_session_from_yesterday_counts_only_today_s_requests(self):
        root = self.folder / 'codex/sessions'
        (root / '2026/12/07').mkdir(parents=True)
        self.enterContext(patch.object(paths, 'CODEX', self.folder / 'codex'))

        def count(at, total):
            return json.dumps({'timestamp': at, 'payload': {'type': 'token_count', 'info': {
                'total_token_usage': {'input_tokens': total, 'output_tokens': 0},
                'last_token_usage': {'input_tokens': 1_000_000, 'output_tokens': 0}}}})
        events = [json.dumps({'payload': {'model_provider': 'azure'}}),
                  json.dumps({'type': 'turn_context', 'payload': {'model': 'gpt-6.1-sol'}}),
                  count(self.before, 1_000_000), count(self.inside, 2_000_000)]
        (root / '2026/12/07/one.jsonl').write_text('\n'.join(events) + '\n')
        prices = self.folder / 'prices.json'
        table = {tier: {'input': 1.0, 'cached': 0.1, 'cache_write': 1.25, 'output': 8.0} for tier in ('short', 'long')}
        prices.write_text(json.dumps({'models': {'gpt-6.1-sol': {'at': self.now, 'prices': table}}}))
        with patch.object(foundry_spend, 'PRICES_FILE', prices):
            state = spend_guard.spend(spend_guard.FOUNDRY, self.now)
        self.assertEqual((state['requests'], state['usd']), (1, 1.0))


PAUSED = spend_guard.Paused('Azure Foundry reached its daily limit.')
THREAD = '0f8fad5b-d9cb-469f-a165-70867728950e'


class CallSiteTests(unittest.TestCase):
    """A paused route starts no paid process: each launch path calls the guard before it builds a command."""

    def test_codex_launch_profile(self):
        with patch.object(codex_provider, 'chosen', return_value='foundry'), \
                patch.object(codex_provider, 'readiness', return_value=(True, '', None)), \
                patch.object(spend_guard, 'check', side_effect=PAUSED) as check:
            with self.assertRaises(spend_guard.Paused):
                codex_provider.launch_profile()
        check.assert_called_once_with(spend_guard.FOUNDRY)
        with patch.object(codex_provider, 'chosen', return_value='plan'), \
                patch.object(spend_guard, 'check', side_effect=PAUSED):
            self.assertIsNone(codex_provider.launch_profile())

    def test_delegate_foundry_signin(self):
        with patch.object(delegate, '_check_signin'), \
                patch.object(codex_provider, 'readiness', return_value=(True, '', None)), \
                patch.object(spend_guard, 'check', side_effect=PAUSED) as check:
            with self.assertRaises(spend_guard.Paused):
                delegate._launch_profile('codex', {'signin': 'foundry', 'launch_role': 'advisor'})
        check.assert_called_once_with(spend_guard.FOUNDRY)

    def test_delegate_vertex_test_tab(self):
        with patch.object(roles, 'paid_allowed', return_value=True), \
                patch.object(antigravity_provider, 'vertex_ready', return_value=True), \
                patch.object(spend_guard, 'check', side_effect=PAUSED) as check:
            with self.assertRaisesRegex(ValueError, 'daily limit'):
                delegate._launch_credential('antigravity', {},
                                            {'signin': antigravity_provider.VERTEX, 'launch_role': 'test'})
        check.assert_called_once_with(spend_guard.VERTEX)

    def test_antigravity_gemini_key_launch_and_the_free_model_list(self):
        with patch.object(antigravity_provider, '_choice', return_value=('gemini-key',)), \
                patch.object(antigravity_provider, '_key_set', return_value=True), \
                patch.object(spend_guard, 'check', side_effect=PAUSED) as check:
            with self.assertRaises(spend_guard.Paused):
                antigravity_provider.launch({'id': '%1'})
            self.assertEqual(antigravity_provider.launch(None, guard=False), antigravity_provider.GEMINI_KEY)
        check.assert_called_once_with(spend_guard.GEMINI_KEY)

    def test_helper_send_and_test_tab_reuse(self):
        with patch.object(spend_guard, 'check', side_effect=PAUSED) as check, \
                patch.object(agent_tabs.review_links, 'check_agent_send') as send:
            with self.assertRaisesRegex(ValueError, 'daily limit'):
                agent_tabs._before_helper_send({'id': '%2', 'agent': 'codex', 'codex_profile': 'foundry'}, Mock())
        check.assert_called_once_with(spend_guard.FOUNDRY)
        send.assert_not_called()

    def test_a_foundry_profile_is_a_paid_start_and_other_profiles_are_free(self):
        with patch.object(spend_guard, 'check', side_effect=PAUSED) as check:
            for agent, profile in (('codex', None), ('claude', 'foundry'), ('codex', 'other')):
                spend_guard.check_profile(agent, profile)
            check.assert_not_called()
            with self.assertRaises(spend_guard.Paused):
                spend_guard.check_profile('codex', 'foundry')
        check.assert_called_once_with(spend_guard.FOUNDRY)

    def test_a_copy_of_a_foundry_chat(self):
        run = Mock()
        entry = {'id': '%1', 'agent': 'codex', 'thread': THREAD, 'codex_profile': 'foundry'}
        with patch.object(spend_guard, 'check', side_effect=PAUSED):
            with self.assertRaises(spend_guard.Paused):
                terminal_input.fork_chat(entry, [entry], '/tmp', run=run)
        run.assert_not_called()

    def test_a_wake_of_a_sleeping_foundry_tab(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        asleep = {'thread': THREAD, 'cwd': folder, 'agent': 'codex', 'profile': 'foundry'}
        with patch.object(spend_guard, 'check', side_effect=PAUSED):
            with self.assertRaisesRegex(sleep_tabs.Refused, 'daily limit'):
                sleep_tabs._wake_chat({'sleeping': asleep}, THREAD)
            self.assertIs(sleep_tabs._wake_chat({'sleeping': dict(asleep, profile=None)}, THREAD)['profile'], None)

    def test_an_undo_that_reopens_a_foundry_tab(self):
        env = Mock()
        tab = {'agent': 'codex', 'thread': THREAD, 'profile': 'foundry', 'session': 'main', 'folder': '/tmp'}
        with patch.object(undo.sleep_state, 'check_thread_owner'), \
                patch.object(spend_guard, 'check', side_effect=PAUSED), \
                patch.object(undo, '_target_session') as target:
            with self.assertRaisesRegex(undo.Refused, 'daily limit'):
                undo._reopen(tab, env)
        target.assert_not_called()
        env.run.assert_not_called()

    def test_continue_on_foundry(self):
        import continuations
        run = Mock()
        entry = {'id': '%1', 'agent': 'claude', 'thread': THREAD}
        body = {'target': 'codex-foundry', 'request': 'r1'}
        with patch.object(codex_provider, 'readiness', return_value=(True, '', None)), \
                patch.object(codex_provider, '_provider_name', return_value='azure'), \
                patch.object(spend_guard, 'check', side_effect=PAUSED) as check:
            with self.assertRaisesRegex(ValueError, 'daily limit'):
                continuations.start(entry, body, '/tmp', [], '', run)
            # The preview digest builds the command too; it is a read, not a launch.
            continuations.version(entry, 'codex-foundry', [], '')
        check.assert_called_once_with(spend_guard.FOUNDRY)
        run.assert_not_called()

    def test_restart_and_auto_resume_check_before_they_build_the_command(self):
        for module, command in ((restart_tab, 'command = terminal_input.resume_command('),
                                (auto_resume, "command = resume_command(thread, agent=tab['agent']")):
            with self.subTest(module=module.__name__):
                source = Path(module.__file__).read_text(encoding='utf-8')
                guard = source.index('spend_guard.check_profile(')
                self.assertLess(guard, source.index(command))


class LedgerTests(unittest.TestCase):
    def test_the_tap_keeps_the_last_usage_across_chunk_edges(self):
        tap = gemini_proxy.UsageTap()
        first = b'data: {"usageMetadata": {"promptTokenCount": 1}}\r\n\r\n'
        last = b'data: {"candidates": [], "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3}}\r\n\r\n'
        stream = first + last
        for index in range(0, len(stream), 5):
            tap.feed(stream[index:index + 5])
        tap.close()
        self.assertEqual(tap.usage, {'promptTokenCount': 7, 'candidatesTokenCount': 3})

    def test_an_oversized_line_is_skipped_not_held(self):
        tap = gemini_proxy.UsageTap()
        with patch.object(gemini_proxy, 'MAX_EVENT', 10):
            tap.feed(b'data: {"usageMetadata": {"promptTokenCount": 99}}')
            tap.feed(b'\ndata: {"usageMetadata": {"promptTokenCount": 2}}\n')
        self.assertEqual(tap.usage, {'promptTokenCount': 2})

    def test_a_response_without_usage_is_uncounted(self):
        for usage in (None, {}, {'promptTokenCount': -1}, {'promptTokenCount': True}):
            with self.subTest(usage=usage):
                self.assertTrue(json.loads(gemini_proxy.ledger_line('m', usage, 1))['uncounted'])
        row = json.loads(gemini_proxy.ledger_line('m', {'promptTokenCount': 4, 'thoughtsTokenCount': 2}, 1))
        self.assertEqual(row, {'at': 1, 'model': 'm', 'prompt': 4, 'cached': 0, 'candidates': 0, 'thoughts': 2,
                               'tool': 0})

    def test_the_ledger_folder_must_belong_to_this_user(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.assertEqual(gemini_proxy.open_ledger(str(folder / 'new')), str(folder / 'new'))
        self.assertEqual(os.stat(folder / 'new').st_mode & 0o777, 0o700)
        (folder / 'file').write_text('')
        self.assertIsNone(gemini_proxy.open_ledger(str(folder / 'file')))
        (folder / 'link').symlink_to(folder / 'new')
        self.assertIsNone(gemini_proxy.open_ledger(str(folder / 'link')))
        gemini_proxy.write_ledger(str(folder / 'new'), '{"at": 1}\n', at=0)
        self.assertEqual((folder / 'new/1970-01-01.jsonl').read_text(), '{"at": 1}\n')
        self.assertEqual(os.stat(folder / 'new/1970-01-01.jsonl').st_mode & 0o777, 0o600)


if __name__ == '__main__':
    unittest.main()

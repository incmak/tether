"""Tests for the transcript readers, incremental cache, and comparison windows."""
import unittest_isolated  # noqa: F401
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import optimizations as opts
import optimizations_metrics as metrics
import paths
import tether_zone


NOW = datetime(2026, 12, 7, 18, tzinfo=timezone.utc)


def claude(at, turn, context=200000, *, request=None, effort='high', tools=(), session='claude-session'):
    row = {'type': 'assistant', 'timestamp': at.isoformat(), 'sessionId': session, 'effort': effort,
           'message': {'id': turn, 'usage': {'input_tokens': 10, 'cache_creation_input_tokens': 20,
                                            'cache_read_input_tokens': context - 30, 'output_tokens': 12},
                       'content': [dict(type='tool_use', name=name, id=id) for name, id in tools]}}
    if request:
        row['requestId'] = request
    return row


def codex(at, kind, **payload):
    if kind != 'turn_context':
        payload = {'type': kind, **payload}
    return dict(timestamp=at.isoformat(), type='turn_context' if kind == 'turn_context' else 'event_msg', payload=payload)


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(paths, CACHE=self.root / 'cache', CLAUDE=self.root / 'claude',
                                         CODEX=self.root / 'codex', CONFIG=self.root / 'config'))
        self.enterContext(patch.dict(os.environ, CODEX_HOME=''))
        self.zone = self.enterContext(patch.object(tether_zone, 'zone', return_value=ZoneInfo('Asia/Kolkata')))

    def write(self, file, records, mode='w'):
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open(mode) as stream:
            for row in records:
                stream.write((row if isinstance(row, str) else json.dumps(row)) + '\n')

    def test_scan_deduplicates_turns_and_mcp_calls_and_rescans_only_changed_files(self):
        projects = paths.CLAUDE / 'projects'
        a = projects / 'a.jsonl'
        b = projects / 'b.jsonl'
        rollout = paths.CODEX / 'sessions' / 'one.jsonl'
        second = rollout.with_name('two.jsonl')
        yesterday = NOW.replace(hour=16) - timedelta(days=1)
        tool = ('mcp__claude_ai_Google_Drive__search', 'tool-1')
        server = {'server': 'atlassian', 'tool': 'read'}
        self.write(b, [claude(NOW, 'other-message', 600000, request='same', tools=[tool]),
                       claude(yesterday, 'fallback', 199000, effort='xhigh', session='other',
                              tools=[(tool[0], 'tool-2')])])
        self.write(a, [claude(NOW, 'original', 200000, request='same', tools=[tool]),
                       claude(NOW, 'duplicate-block', 450000, request='same', tools=[tool]),
                       claude(NOW, 'message-only', 300000, effort='max'),
                       claude(NOW, 'message-only', 700000),
                       claude(NOW - timedelta(days=60), 'old')])
        self.write(rollout, [codex(NOW, 'token_count', info={'last_token_usage': {'input_tokens': 200001}}),
                             codex(NOW, 'token_count', info={'last_token_usage': {'input_tokens': 0}}),
                             codex(NOW, 'token_count', info=None),
                             codex(NOW, 'turn_context', effort='ultra'),
                             codex(NOW, 'mcp_tool_call_begin', call_id='one', invocation=server),
                             codex(NOW, 'mcp_tool_call_end', call_id='one', invocation=server),
                             codex(NOW, 'mcp_tool_call_end', call_id='end-only', invocation=server),
                             codex(NOW, 'item_started', item={'id': 'three', 'type': 'McpToolCall', **server}),
                             codex(NOW, 'item_completed', item={'id': 'three', 'type': 'McpToolCall', **server}),
                             codex(NOW, 'unrelated', server='atlassian'), '{incomplete'])
        self.write(second, [codex(NOW, 'item_completed', item={'id': 'four', 'type': 'McpToolCall', **server}),
                            codex(NOW - timedelta(days=30), 'mcp_tool_call_end', call_id='old', invocation=server)])
        (paths.CODEX / 'config.toml').write_text('[mcp_servers.atlassian]\ncommand="fixture"\n')
        with (patch.object(metrics, '_claude_inventory', return_value=['claude.ai Google Drive']) as inventory,
              patch.object(metrics, '_claude_partials', wraps=metrics._claude_partials) as claude_reads,
              patch.object(metrics, '_codex_partials', wraps=metrics._codex_partials) as codex_reads):
            self.assertTrue(metrics.scan(now=NOW))
            summary = metrics.snapshot()
            self.assertEqual(summary['inventory'], {'claude': ['claude.ai Google Drive'], 'codex': ['atlassian']})
            self.assertEqual(summary['days']['claude']['2026-12-07'],
                             dict(turns=2, context_sum=500000, output_sum=24, over_200k=1, effort={'high': 1, 'max': 1}))
            self.assertEqual(summary['days']['claude']['2026-12-06']['effort'], {'xhigh': 1})
            self.assertEqual(set(summary['days']['claude']), {'2026-12-06', '2026-12-07'})
            self.assertEqual(summary['days']['codex']['2026-12-07'],
                             dict(turns=1, input_sum=200001, over_200k=1, effort={'ultra': 1}))
            self.assertEqual(summary['usage'], {'claude': {'claude_ai_Google_Drive': {'calls_30d': 2, 'sessions_30d': 2}},
                                                'codex': {'atlassian': {'calls_30d': 4, 'sessions_30d': 2}}})
            self.assertEqual((claude_reads.call_count, codex_reads.call_count), (2, 2))

            self.write(b, [claude(NOW, 'new', 420000, effort='medium')], mode='a')
            self.assertTrue(metrics.scan(now=NOW + timedelta(hours=1)))
            self.assertEqual((claude_reads.call_count, codex_reads.call_count), (3, 2))
            self.assertEqual(claude_reads.call_args.args[0], b)
            self.assertEqual(metrics.snapshot()['days']['claude']['2026-12-07']['context_sum'], 920000)
            inventory.assert_called_once()

            a.unlink()
            self.assertTrue(metrics.scan(now=NOW + timedelta(days=1)))
            self.assertEqual((claude_reads.call_count, codex_reads.call_count), (3, 2))
            self.assertEqual(metrics.snapshot()['days']['claude']['2026-12-07']['context_sum'], 1020000)
            self.assertEqual(inventory.call_count, 2)

    def test_scan_uses_tether_local_day_and_reattributes_on_zone_change(self):
        at = NOW.replace(hour=20)
        file = paths.CLAUDE / 'projects' / 'one.jsonl'
        self.write(file, [claude(at, 'one')])
        with patch.object(metrics, '_claude_inventory', return_value=[]):
            metrics.scan(now=at)
            self.assertIn('2026-12-08', metrics.snapshot()['days']['claude'])
            self.zone.return_value = ZoneInfo('UTC')
            metrics.scan(now=at + timedelta(minutes=30))
        self.assertEqual(set(metrics.snapshot()['days']['claude']), {'2026-12-07'})

    def test_failed_scan_keeps_previous_result_and_same_day_inventory_attempt(self):
        file = paths.CLAUDE / 'projects' / 'one.jsonl'
        self.write(file, [claude(NOW, 'one')])
        with patch.object(metrics, '_claude_inventory', side_effect=[['fixture'], None]) as inventory:
            metrics.scan(now=NOW)
            previous = metrics.snapshot()
            self.write(file, [claude(NOW, 'two')], mode='a')
            later = NOW + timedelta(days=1)
            with patch.object(metrics, '_claude_partials', side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    metrics.scan(now=later)
            result = metrics.snapshot()
            self.assertEqual(result['scan_error'], 'Optimization scan failed (PermissionError).')
            self.assertEqual(result['days'], previous['days'])
            self.assertEqual(result['inventory'], previous['inventory'])
            self.assertEqual(result['scanned_at'], previous['scanned_at'])
            self.assertTrue(metrics.scan(now=later + timedelta(minutes=10)))
            self.assertIsNone(metrics.snapshot()['scan_error'])
            self.assertEqual(metrics.snapshot()['inventory'], previous['inventory'])
            self.assertEqual(inventory.call_count, 2)

    def test_inventory_uses_guard_devnull_timeout_and_first_colon_space(self):
        output = ('Checking MCP server health…\n\n'
                  'claude.ai Google Drive: https://example.test - Connected\n'
                  'plugin:vendor:service: http://localhost - Connected\n'
                  'local: /bin/fixture --option\n')
        with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, output, '')) as run:
            self.assertEqual(metrics._claude_inventory(), ['claude.ai Google Drive', 'local', 'plugin:vendor:service'])
            self.assertEqual(run.call_args.args, (['claude', 'mcp', 'list'],))
            self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
            self.assertEqual(run.call_args.kwargs['timeout'], 90)
            self.assertEqual(run.call_args.kwargs['env']['TETHER_LAUNCH'], '1')

    def test_inventory_success_survives_a_later_failed_scan(self):
        with patch.object(metrics, '_claude_inventory', return_value=['new connector']) as inventory:
            with patch.object(metrics, '_partials', side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    metrics.scan(now=NOW)
            self.assertNotIn('inventory', metrics.snapshot())
            metrics.scan(now=NOW + timedelta(hours=1))
            self.assertEqual(metrics.snapshot()['inventory']['claude'], ['new connector'])
            inventory.assert_called_once()

    def test_scan_lock_timeout_and_launch_trim(self):
        for delta in (timedelta(days=-61), timedelta(days=-59), timedelta(seconds=1)):
            metrics.append_launch(dict(at=(NOW + delta).isoformat(), agent='codex', applied=[]))
        with metrics._file_lock('scan.lock'):
            self.assertFalse(metrics.scan(now=NOW))
        with patch.object(metrics, '_claude_inventory', return_value=[]):
            metrics.scan(now=NOW)
        rows = list(metrics._records(metrics._cache('launches.jsonl')))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1]['at'], (NOW + timedelta(seconds=1)).isoformat())
        with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('scan', 900)) as run:
            metrics._scan_subprocess()
            self.assertEqual(run.call_args.args[0][:3], ['nice', '-n', '19'])
            self.assertEqual(run.call_args.kwargs['timeout'], 900)
        self.assertEqual(metrics.snapshot()['scanned_at'], NOW.isoformat())
        self.assertEqual(metrics.snapshot()['scan_error'], 'Optimization scan took longer than 15 minutes.')


class MetricTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(tether_zone, 'zone', return_value=ZoneInfo('UTC')))
        self.opt = opts._OPTIMIZATIONS['early-trim'][1]
        self.state = opts._state()
        self.state['created'] = '2026-12-04T17:30:00Z'
        self.summary = {'days': {'claude': {
            '2026-11-26': {'turns': 100, 'context_sum': 10000000},
            '2026-11-27': {'turns': 20, 'context_sum': 4000000, 'over_200k': 5},
            '2026-11-29': {'turns': 10, 'context_sum': 4000000, 'over_200k': 10},
            '2026-12-03': {'turns': 70, 'context_sum': 14000000, 'over_200k': 10},
            '2026-12-04': {'turns': 15, 'context_sum': 1500000},
            '2026-12-05': {'turns': 40, 'context_sum': 4000000},
            '2026-12-06': {'turns': 120, 'context_sum': 12000000},
            '2026-12-07': {'turns': 25, 'context_sum': 2500000},
        }}}

    def rows(self, now=NOW):
        return metrics.metrics_for(self.opt, self.state, summary=self.summary, since=self.state['created'], now=now)

    def test_weighted_periods_null_days_and_exact_200_turn_threshold(self):
        claude, codex, over = self.rows()
        self.assertEqual(claude['status'], 'ready')
        self.assertEqual(claude['baseline'], {'from': '2026-11-27', 'to': '2026-12-03', 'value': 220000})
        self.assertEqual(claude['current'], {'from': '2026-12-04', 'to': '2026-12-07', 'value': 100000})
        self.assertEqual(claude['change_pct'], -54.5)
        self.assertEqual(over['baseline']['value'], 25)
        self.assertEqual(over['change_pct'], -100)
        self.assertEqual(codex['status'], 'no-baseline')
        self.assertEqual(len(claude['series']), 28)
        self.assertEqual(claude['series'][0], {'day': '2026-11-10', 'n': 0, 'value': None})
        self.assertEqual(claude['series'][-1], {'day': '2026-12-07', 'n': 25, 'value': 100000})

    def test_fewer_than_two_full_days_or_200_turns_keeps_collecting(self):
        row = self.rows(NOW - timedelta(days=1))[0]
        self.assertEqual(row['status'], 'collecting')
        self.assertIsNone(row['current'])
        self.summary['days']['claude']['2026-12-07']['turns'] -= 1
        self.assertEqual(self.rows()[0]['status'], 'collecting')
        del self.summary['days']['claude']['2026-11-29']
        self.assertEqual(self.rows()[0]['status'], 'no-baseline')

    def test_effort_uses_turn_context_samples_and_zero_baseline_has_no_percent_change(self):
        self.opt = opts._OPTIMIZATIONS['effort-ceiling'][1]
        self.summary = {'days': {'codex': {day: {'turns': 0, 'effort': {'high': 100, 'xhigh': high, 'ultra': ultra}}
                                           for day, high, ultra in [('2026-12-01', 0, 0), ('2026-12-02', 0, 0),
                                                                    ('2026-12-03', 0, 0), ('2026-12-05', 5, 20),
                                                                    ('2026-12-06', 5, 20)]}}}
        codex = self.rows()[1]
        self.assertEqual(codex['status'], 'ready')
        self.assertEqual(codex['current']['value'], 20)
        self.assertIsNone(codex['change_pct'])
        self.assertEqual(codex['series'][-2], {'day': '2026-12-06', 'n': 125, 'value': 20})

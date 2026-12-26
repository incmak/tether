"""Tests for B1508: changing mode while working across Claude, Antigravity, and Codex, with full key traces."""
import unittest_isolated  # noqa: F401
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import footer
import server
import terminal_input

FIXTURES = Path(__file__).parent / 'fixtures'
AGY_IDLE = FIXTURES / 'antigravity_1.5.28_commands' / 'modes'
AGY_PANELS = FIXTURES / 'antigravity_1.5.28_commands' / 'panels'
AGY_WORK = FIXTURES / 'antigravity_1.5.31_working_modes'
AGY_APPROVAL = FIXTURES / 'antigravity_1.5.31_approval'
CLAUDE_WORK = FIXTURES / 'claude_2.1.347_working_modes'
CLAUDE_APPROVAL = FIXTURES / 'claude_2.1.337_approval_narrow'


def _post_mode(entry, mode, frames, *, version=None):
    """Run server.Handler.do_POST for /mobile/api/mode and return (status, payload, keys_sent)."""
    state = {'idx': 0}
    keys = []

    def fake_run(argv, **kwargs):
        if len(argv) >= 2 and argv[1] == 'capture-pane':
            return SimpleNamespace(stdout=frames[min(state['idx'], len(frames) - 1)], returncode=0)
        if len(argv) >= 2 and argv[1] == 'send-keys':
            key = argv[-1]
            keys.append(key)
            if state['idx'] + 1 < len(frames):
                state['idx'] += 1
            return SimpleNamespace(stdout='', returncode=0)
        return SimpleNamespace(stdout='', returncode=0)

    def fake_capture(*args, **kwargs):
        return frames[min(state['idx'], len(frames) - 1)]

    responses = []
    raw = json.dumps({'session': entry['id'], 'thread': entry['thread'], 'mode': mode}).encode()
    handler = server.Handler.__new__(server.Handler)
    handler.command = 'POST'
    handler.path = '/mobile/api/mode'
    handler.headers = {
        'X-Codex-Mobile': '1',
        'Origin': 'http://127.0.0.1',
        'Host': '127.0.0.1',
        'Content-Length': str(len(raw)),
    }
    handler.rfile = io.BytesIO(raw)
    handler.deny = lambda: False
    handler.respond = lambda code, body: responses.append((code, body))

    with patch.object(server, 'choose', return_value=entry), \
            patch.object(server, 'verify'), \
            patch.object(server.pane_transition, 'check'), \
            patch.object(server, 'capture', side_effect=fake_capture), \
            patch.object(server, 'agent_version', return_value=version), \
            patch.object(server.subprocess, 'run', side_effect=fake_run), \
            patch.object(footer.time, 'sleep'):
        handler.do_POST()

    assert len(responses) == 1, responses
    return responses[0][0], responses[0][1], keys


class ModeWhileWorkingTests(unittest.TestCase):
    agy_entry = {'id': '%45', 'agent': 'antigravity', 'owner_pid': 45, 'writable': True, 'thread': 't-agy'}
    claude_entry = {'id': '%46', 'agent': 'claude', 'owner_pid': 46, 'writable': True, 'thread': 't-claude'}
    codex_entry = {'id': '%47', 'agent': 'codex', 'owner_pid': 47, 'writable': True, 'thread': 't-codex'}

    def test_antigravity_mode_screen_reads_working_captures(self):
        cases = (
            (AGY_WORK / 'working_auto_120.ansi', 'auto'),
            (AGY_WORK / 'working_plan_120.ansi', 'plan'),
            (AGY_WORK / 'working_default_120.ansi', 'default'),
            (AGY_WORK / 'working_accept_edits_120.ansi', 'accept-edits'),
            (AGY_WORK / 'working_draft_auto_120.ansi', 'auto'),
            (AGY_WORK / 'working_draft_plan_120.ansi', 'plan'),
            (AGY_WORK / 'working_queued_auto_120.ansi', 'auto'),
            (AGY_WORK / 'working_queued_plan_120.ansi', 'plan'),
            (AGY_WORK / 'working_plan_50.ansi', 'plan'),
            (FIXTURES / 'antigravity_1.5.22_working' / 'working_accept_edits_mode.ansi', 'accept-edits'),
            (FIXTURES / 'antigravity_1.5.22_working' / 'working_loading_task_panel.ansi', 'default'),
            (FIXTURES / 'antigravity_1.5.25_queue' / 'h20_queued16_w120.ansi', 'default'),
        )
        for path, expected in cases:
            with self.subTest(fixture=path.name):
                self.assertEqual(footer.antigravity_mode_screen(path.read_text(encoding='utf-8')),
                                 {'observed': True, 'mode': expected})

    def test_antigravity_api_mode_while_working_key_traces(self):
        # Empty working composer: default -> accept-edits -> auto (2 BTab presses).
        frames = [
            (AGY_WORK / 'working_default_120.ansi').read_text(encoding='utf-8'),
            (AGY_WORK / 'working_accept_edits_120.ansi').read_text(encoding='utf-8'),
            (AGY_WORK / 'working_auto_120.ansi').read_text(encoding='utf-8'),
        ]
        status, body, keys = _post_mode(self.agy_entry, 'auto', frames)
        self.assertEqual((status, body, keys), (200, {'mode': 'auto'}, ['BTab', 'BTab']))

        # Working composer with draft: auto -> plan (1 BTab press).
        frames_draft = [
            (AGY_WORK / 'working_draft_auto_120.ansi').read_text(encoding='utf-8'),
            (AGY_WORK / 'working_draft_plan_120.ansi').read_text(encoding='utf-8'),
        ]
        status, body, keys = _post_mode(self.agy_entry, 'plan', frames_draft)
        self.assertEqual((status, body, keys), (200, {'mode': 'plan'}, ['BTab']))

        # Working composer with queued message: auto -> plan (1 BTab press).
        frames_queued = [
            (AGY_WORK / 'working_queued_auto_120.ansi').read_text(encoding='utf-8'),
            (AGY_WORK / 'working_queued_plan_120.ansi').read_text(encoding='utf-8'),
        ]
        status, body, keys = _post_mode(self.agy_entry, 'plan', frames_queued)
        self.assertEqual((status, body, keys), (200, {'mode': 'plan'}, ['BTab']))

        # Working 50-col composer without queue: plan -> default (1 BTab press).
        plan_50 = (AGY_WORK / 'working_plan_50.txt').read_text(encoding='utf-8')
        default_50 = plan_50.replace('plan · Gemini 4 Neon · low', '       Gemini 4 Neon · low')
        self.assertNotEqual(default_50, plan_50)
        status, body, keys = _post_mode(self.agy_entry, 'default', [plan_50, default_50])
        self.assertEqual((status, body, keys), (200, {'mode': 'default'}, ['BTab']))

    def test_antigravity_api_mode_vetoes_and_mid_cycle_abort(self):
        # Idle cycle still equals main's exact key trace.
        idle_frames = [
            (AGY_IDLE / 'auto.txt').read_text(encoding='utf-8'),
            (AGY_IDLE / 'plan.txt').read_text(encoding='utf-8'),
            (AGY_IDLE / 'default.txt').read_text(encoding='utf-8'),
            (AGY_IDLE / 'accept-edits.txt').read_text(encoding='utf-8'),
        ]
        status, body, keys = _post_mode(self.agy_entry, 'accept-edits', idle_frames)
        self.assertEqual((status, body, keys), (200, {'mode': 'accept-edits'}, ['BTab', 'BTab', 'BTab']))

        # B1561: a narrow pane drops the status, and the hint in the empty box still names the mode.
        queued_50 = (AGY_WORK / 'working_queued_50.ansi').read_text(encoding='utf-8')
        self.assertEqual(_post_mode(self.agy_entry, 'plan', [queued_50]), (200, {'mode': 'plan'}, []))

        # Zero-key refusals: no status and no hint, approvals, trust, panel, slash menu,
        # and disagreeing working/footer screens.
        work_auto = (AGY_WORK / 'working_auto_120.txt').read_text(encoding='utf-8')
        work_queued = (AGY_WORK / 'working_queued_auto_120.txt').read_text(encoding='utf-8')
        refused = (
            ('bare_esc_to_cancel', work_auto.replace('auto · Gemini 4 Neon · low', ''), 'Cannot read'),
            ('spinner_with_idle_hint', work_auto.replace('esc to cancel', '? for shortcuts'), 'Cannot read'),
            ('spinner_with_bare_draft_footer', work_auto.replace('esc to cancel', ' ' * 13), 'Cannot read'),
            ('queued_row_with_esc_hint', work_queued.replace('  Press up to edit queued messages', 'esc to cancel' + ' ' * 21), 'Cannot read'),
            ('queue_hint_without_queue_row', work_auto.replace('esc to cancel' + ' ' * 21, '  Press up to edit queued messages'), 'verify'),
            ('approval_command_120', (AGY_APPROVAL / 'command_four_120.ansi').read_text(encoding='utf-8'), 'pending approval'),
            ('approval_create_120', (AGY_APPROVAL / 'create_120.ansi').read_text(encoding='utf-8'), 'pending approval'),
            ('approval_mcp_120', (FIXTURES / 'antigravity_1.5.30_mcp' / 'mcp_120.ansi').read_text(encoding='utf-8'), 'pending approval'),
            ('trust_50', (FIXTURES / 'antigravity_1.5.24_trust' / 'trust_50.txt').read_text(encoding='utf-8'), 'pending approval'),
            ('panel_context', (AGY_PANELS / 'context.txt').read_text(encoding='utf-8'), 'verify'),
            ('slash_menu', (FIXTURES / 'antigravity_1.5.28_commands' / 'slash_menu.txt').read_text(encoding='utf-8'), 'Cannot read'),
        )
        for name, screen, expected_error in refused:
            with self.subTest(case=name):
                status, body, keys = _post_mode(self.agy_entry, 'plan', [screen])
                self.assertEqual(keys, [], f'{name} sent unexpected keys: {keys}')
                self.assertEqual(status, 503)
                self.assertIn(expected_error, body['error'])

        # Mid-cycle approval popping up after BTab #1: strict abort with NO second key.
        mid_approval = [
            (AGY_WORK / 'working_default_120.ansi').read_text(encoding='utf-8'),
            (AGY_APPROVAL / 'command_four_120.ansi').read_text(encoding='utf-8'),
        ]
        status, body, keys = _post_mode(self.agy_entry, 'auto', mid_approval)
        self.assertEqual(keys, ['BTab'])
        self.assertEqual(status, 409)

        # Pending tool confirmation in agy's status report refuses even when the screen still shows a working composer:
        # 0 keys before BTab #1, and strict abort ['BTab'] when it appears mid-cycle.
        with patch.object(terminal_input, 'current_report', return_value={'tool_confirmation_pending': True}):
            status, body, keys = _post_mode(
                self.agy_entry, 'auto',
                [(AGY_WORK / 'working_default_120.ansi').read_text(encoding='utf-8')],
            )
            self.assertEqual((status, keys), (409, []))
        reports = iter([{'tool_confirmation_pending': False}, {'tool_confirmation_pending': True}])
        with patch.object(terminal_input, 'current_report',
                          side_effect=lambda *_a, **_kw: next(reports, {'tool_confirmation_pending': True})):
            status, body, keys = _post_mode(
                self.agy_entry, 'auto',
                [(AGY_WORK / 'working_default_120.ansi').read_text(encoding='utf-8'),
                 (AGY_WORK / 'working_accept_edits_120.ansi').read_text(encoding='utf-8')],
            )
            self.assertEqual((status, keys), (409, ['BTab']))

        # B1561: a verified composer that hides its mode does not stop the ring, so a refusal ends on the first mode.
        mid_narrow = [
            (AGY_WORK / 'working_default_120.ansi').read_text(encoding='utf-8'),
            work_auto.replace('auto · Gemini 4 Neon · low', ''),
            (AGY_WORK / 'working_default_120.ansi').read_text(encoding='utf-8'),
        ]
        status, body, keys = _post_mode(self.agy_entry, 'auto', mid_narrow)
        self.assertEqual((status, keys), (503, ['BTab', 'BTab']))
        self.assertIn('The mode is still default.', body['error'])

    def test_antigravity_footer_endpoint_reads_working_mode(self):
        responses = []
        handler = server.Handler.__new__(server.Handler)
        handler.command = 'GET'
        handler.path = '/mobile/api/footer?session=%2545'
        handler.headers = {}
        handler.deny = lambda: False
        handler.respond = lambda code, body: responses.append((code, body))
        working_plan = (AGY_WORK / 'working_plan_120.ansi').read_text(encoding='utf-8')
        with patch.object(server, 'choose', return_value=self.agy_entry), \
                patch.object(server, 'capture', return_value=working_plan), \
                patch.object(server.antigravity, 'active_mode', return_value='default'):
            handler.do_GET()
        self.assertEqual(responses, [(200, {'mode': 'plan'})])

    def test_claude_and_codex_api_mode_key_traces(self):
        # Claude 2.1.347 working 120-col: auto -> manual -> accept -> plan (3 BTab presses).
        claude_frames = [
            (CLAUDE_WORK / 'working_auto_120.ansi').read_text(encoding='utf-8'),
            (CLAUDE_WORK / 'working_manual_120.ansi').read_text(encoding='utf-8'),
            (CLAUDE_WORK / 'working_accept_edits_120.ansi').read_text(encoding='utf-8'),
            (CLAUDE_WORK / 'working_plan_120.ansi').read_text(encoding='utf-8'),
        ]
        status, body, keys = _post_mode(self.claude_entry, 'plan', claude_frames, version='2.1.347')
        self.assertEqual((status, body, keys), (200, {'mode': 'plan'}, ['BTab', 'BTab', 'BTab']))

        # Claude 2.1.347 working 60-col (edge-clipped suffix): auto -> manual (1 BTab press).
        claude_60 = [
            (CLAUDE_WORK / 'working_auto_60.ansi').read_text(encoding='utf-8'),
            (CLAUDE_WORK / 'working_manual_60.ansi').read_text(encoding='utf-8'),
        ]
        status, body, keys = _post_mode(self.claude_entry, 'default', claude_60, version='2.1.347')
        self.assertEqual((status, body, keys), (200, {'mode': 'default'}, ['BTab']))

        # Claude approval, question, trust, dialog: 0 keys sent.
        claude_refused = (
            CLAUDE_APPROVAL / 'permission_50_plain.txt',
            FIXTURES / 'claude_2.1.330_trust' / 'home_folder.txt',
            FIXTURES / 'claude_2.1.337_dialogs' / 'permissions-120.ansi',
            FIXTURES / 'claude_2.1.337_model_picker' / '120x40.ansi',
        )
        for path in claude_refused:
            self.assertTrue(path.is_file(), f'Missing fixture: {path}')
            with self.subTest(fixture=path.name):
                status, body, keys = _post_mode(self.claude_entry, 'auto', [path.read_text(encoding='utf-8')],
                                                version='2.1.347')
                self.assertEqual(keys, [])
                self.assertEqual(status, 503)

        # Claude mid-cycle approval after BTab #1: strict prefix ['BTab'], no second key.
        status, body, keys = _post_mode(
            self.claude_entry, 'plan',
            [(CLAUDE_WORK / 'working_auto_120.ansi').read_text(encoding='utf-8'),
             (CLAUDE_APPROVAL / 'permission_50_plain.txt').read_text(encoding='utf-8')],
            version='2.1.347',
        )
        self.assertEqual(keys, ['BTab'])
        self.assertEqual(status, 503)

        # Codex in a terminal: only a direct Codex tab has modes; refuses with 400 and 0 keys.
        codex_working = (FIXTURES / 'codex_0.177.3_composer' / 'working-120.ansi').read_text(encoding='utf-8')
        status, body, keys = _post_mode(self.codex_entry, 'plan', [codex_working])
        self.assertEqual((status, keys), (400, []))
        self.assertIn('direct Codex sessions', body['error'])


if __name__ == '__main__':
    unittest.main()

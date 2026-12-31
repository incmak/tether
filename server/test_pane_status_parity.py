"""Compare the screen readers with their outputs from origin/main before B818."""
import unittest_isolated  # noqa: F401

from contextlib import ExitStack
from functools import partial
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import choice_state
import claude_dialog
import prompt_actions
import side_question
import terminal_input

FIXTURES = Path(__file__).with_name('fixtures')
AGENTS = ('claude', 'codex', 'antigravity')
EXPECTED = FIXTURES / 'b818_pane_status.sha256'


B637_CAPTURES = {'after_pull_multiline_60col', 'after_pull_paste', 'after_pull_wrapped', 'queued_paste',
                 'queued_three', 'queued_three_60col', 'queued_two', 'queued_with_draft',
                 'working_empty_queue_after_key'}


def _without_dialog(prompt):
    return prompt and {key: value for key, value in prompt.items() if key != 'dialog'}


def fingerprints():
    """Hash complete JSON results, including None (the parsers refused the frame)."""
    # The B818 hash covers the frames that existed before B818. B579's agy 1.5.22 frames came later;
    # test_agy_working checks them.
    fixtures = sorted(path for path in FIXTURES.rglob('*') if path.suffix in ('.ansi', '.txt')
                      and path.relative_to(FIXTURES).parts[0] not in ('antigravity_1.5.22_working',
                                                   # B679's live captures: test_approval_identity checks them.
                                                   'claude_2.1.337_approval_narrow', 'antigravity_1.5.24_trust',
                                                   # B919's live captures: test_claude_337_model_picker checks them.
                                                   'claude_2.1.337_model_picker',
                                                   # B1485's 2.1.346 captures: test_claude_screen_parsers checks them.
                                                   'claude_2.1.346_screens',
                                                   # B1485's 2.1.346 question captures: test_native_ask checks them.
                                                   'claude_2.1.346_asks',
                                                   # B670's live captures: test_elicitation_screens checks them.
                                                   'claude_2.1.337_elicitation',
                                                   # B691's live captures: test_claude_dialog checks them.
                                                   'claude_2.1.337_dialogs',
                                                   # B695's captures: test_claude_screen_parsers checks the new keys.
                                                   'claude_2.1.337_screen_keys', 'claude_2.1.332_approvals',
                                                   # B1125's auto-block countdowns are covered by test_auto_block.
                                                   'claude_2.1.337_auto_block',
                                                   # B895's Codex 0.172.0 captures: test_terminal_input, test_footer
                                                   # and test_choice_state check them.
                                                   'codex_0.172.0_model',
                                                   # agy 1.6.1 (B1539) and later trust prompt captures: test_tab_tidy checks them.
                                                   'antigravity_1.6.1_trust', 'antigravity_1.6.2_trust',
                                                   'antigravity_1.6.3_trust', 'antigravity_1.6.4_trust',
                                                   # B2000's agy 1.6.7 lower-case hints: test_agy_lower_case_hints checks them.
                                                   'antigravity_1.6.7_narrow',
                                                   # B1180's Codex 0.170.0 review pointer captures: test_terminal_input
                                                   # checks them.
                                                   'codex_0.170.0_review_pointer',
                                                   # B1214's Codex 0.172.0 rate-limit nudge: test_choice_state,
                                                   # test_tab_tidy and test_terminal_input check them.
                                                   'codex_0.172.0_rate_nudge',
                                                   # B1613's session paused capture: test_native_ask checks it.
                                                   'claude_2.1.357_session_paused',
                                                   # B1407's "Teach auto mode" captures: test_claude_teach_auto_mode
                                                   # checks them.
                                                   'claude_2.1.346_teach_auto_mode', 'claude_2.1.358_teach_auto_mode',
                                                   # B1072's question card captures: test_task_tree_answer checks them.
                                                   'claude_2.1.358_answer',
                                                   # B1701's notices under the mode row: test_footer checks them.
                                                   'claude_2.1.358_mode_notices',
                                                   # B1732's restored-draft footers: test_session_controls checks them.
                                                   # B1771's covered and wrapped footers: test_session_controls checks that no stash reads as gone
                                                   # on them.
                                                   'claude_2.1.358_stash_refused',
                                                   'claude_2.1.358_stash_restored',
                                                   # B1729's tall-command captures: test_codex_tall_command checks them.
                                                   'codex_0.177.3_tall_command', 'codex_0.180.0_tall_command',
                                                   # B1727's agent count row and B1730's Stop screens: test_footer and test_subagent_stop check them.
                                                   'claude_2.1.358_more_agents',
                                                   # B1707's background tasks footers: test_footer checks them.
                                                   'claude_2.1.358_background_tasks',
                                                   # B1678's permission hook captures: test_claude_working checks them.
                                                   'claude_2.1.358_permission_hook',
                                                   # B1629's picture-only drafts: test_claude_21357_picture_draft
                                                   # checks them.
                                                   'claude_2.1.357_picture_draft',
                                                   # B1631's picture-only drafts: test_codex_01773_picture_draft
                                                   # checks them.
                                                   'codex_0.177.3_picture_draft',
                                                   # B1323's Codex 0.177.3 ruled composer, approval and trust captures:
                                                   # test_codex_0177_frame checks them.
                                                   'codex_0.177.3_composer', 'codex_0.177.3_approval',
                                                   'codex_0.177.3_trust',
                                                   # B1668's Codex model names with a space:
                                                   # test_codex_spaced_model checks them.
                                                   'codex_0.180.0_spaced_model',
                                                   # B1337/B1329's Codex 0.177.3 model list, effort and max-settle
                                                   # captures: test_codex_0177_model checks them.
                                                   'codex_0.177.3_model',
                                                   # B1358's Codex 0.177.3 wrapped drafts: test_codex_0177_draft
                                                   # checks them.
                                                   'codex_0.177.3_draft',
                                                   # B1181's Codex 0.180.0 wrapped drafts: test_codex_unchecked_draft
                                                   # checks them.
                                                   'codex_0.180.0_draft',
                                                   # B1669's drafts with no hint row: test_codex_no_hint checks them.
                                                   'codex_0.177.3_no_hint', 'codex_0.180.0_no_hint',
                                                   # B1692's screens with an empty status line: test_codex_empty_status checks them.
                                                   'codex_0.177.3_empty_status', 'codex_0.180.0_empty_status',
                                                   # B1364's captures of a message held during startup:
                                                   # test_codex_startup and
                                                   # test_codex_01773_picture_draft check them.
                                                   'codex_0.177.3_startup', 'codex_0.180.0_startup',
                                                   # B1680's captures of a long message that Codex holds:
                                                   # test_codex_held_long checks them.
                                                   'codex_0.177.3_held_long', 'codex_0.180.0_held_long',
                                                   # B1679's captures of a warning one space after the hints:
                                                   # test_codex_one_space checks them.
                                                   'codex_0.177.3_one_space', 'codex_0.180.0_one_space',
                                                   # B1694's captures of the hint row while a reply streams:
                                                   # test_codex_streaming checks them.
                                                   'codex_0.177.3_streaming', 'codex_0.180.0_streaming',
                                                   # B1815's screens during a /goal: test_codex_goal checks them.
                                                   'codex_0.177.3_goal', 'codex_0.180.0_goal',
                                                   # B1817's Plan mode screens during a turn: test_codex_plan_streaming checks them.
                                                   'codex_0.177.3_plan_streaming', 'codex_0.180.0_plan_streaming',
                                                   # B1699's Plan mode captures: test_codex_plan_mode checks them.
                                                   'codex_0.177.3_plan_mode', 'codex_0.180.0_plan_mode',
                                                   # B1170's Codex 0.144.1 trust card (synthesised from its snapshot):
                                                   # test_codex_trust_card checks it.
                                                   'codex_0.144.1_trust',
                                                   # B1286's Claude 2.1.340 and 2.1.337 shell-mode captures:
                                                   # test_claude_shell_mode checks them.
                                                   'claude_2.1.340_shell_mode',
                                                   'claude_2.1.337_shell_mode',
                                                   'claude_2.1.358_shell_mode',
                                                   # B1204's Claude 2.1.339 full-row wrap captures: test_wrapped_draft
                                                   # checks them.
                                                   'claude_2.1.339_full_row_wrap',
                                                   # B1319's Claude 2.1.346 lowercase "Switch model?" footer:
                                                   # test_native_ask and test_session_controls check them.
                                                   'claude_2.1.346_model_switch',
                                                   # B1423's Claude 2.1.346 long/multi-paragraph draft captures:
                                                   # test_claude_21346_long_draft checks them.
                                                   'claude_2.1.346_long_draft',
                                                   # B1049's Claude 2.1.358 input boxes with an old review request:
                                                   # test_unsent_request checks them.
                                                   'claude_2.1.358_stale_request',
                                                   # B1389's Claude 2.1.358 drafts that end with blanks:
                                                   # test_claude_21346_long_draft checks them.
                                                   'claude_2.1.358_trailing_space',
                                                   # B577's Sleep captures: test_sleep_tabs checks them. origin/main
                                                   # f7a6ebf2 and B577 parse them to the same digests.
                                                   'claude_2.1.332_idle', 'claude_2.1.337_idle', 'idle_tabs',
                                                   # B722's mode captures: test_footer and test_sleep_tabs check them.
                                                   'claude_2.1.337_modes',
                                                   # B738's agy 1.5.25 busy captures: test_agy_working checks them.
                                                   'antigravity_1.5.25_busy',
                                                   # B1039's agy 1.5.25 queue captures: test_agy_working checks them.
                                                   'antigravity_1.5.25_queue',
                                                   # B1145's Vertex captures: test_agy_working checks them.
                                                   'antigravity_1.5.25_vertex',
                                                   # B811's live captures: test_agent_notices and test_terminal_input check them.
                                                   'antigravity_1.5.25_trust',
                                                   # B811's live captures: test_terminal_input checks them.
                                                   'antigravity_1.5.25_panels',
                                                   # B911's agy 1.5.25 Stop captures: test_terminal_input checks them.
                                                   'antigravity_1.5.25_stop',
                                                   # B878's agy 1.5.25 slash captures: test_terminal_input checks them.
                                                   'antigravity_1.5.25_slash',
                                                   # B878's agy 1.5.26 slash captures: test_terminal_input checks them.
                                                   'antigravity_1.5.26_slash',
                                                   # B967's agy 1.5.25 command approvals: test_approval_identity checks them.
                                                   'antigravity_1.5.25_approval',
                                                   # B910's agy 1.5.25 task panel captures: test_agy_working and
                                                   # test_terminal_input check them.
                                                   'antigravity_1.5.25_tasks',
                                                   # B812's `agy models` stdout, not a pane: test_antigravity_models checks it.
                                                   'antigravity_1.5.25_models',
                                                   # B1203's Vertex `agy models` list, not a pane: test_agent_catalog checks it.
                                                   'antigravity_1.5.26_models',
                                                   # B1273's agy 1.5.28 SGR-90 hint captures: test_session_controls checks them.
                                                   'antigravity_1.5.28_hint',
                                                   # B1304's agy 1.5.28 menu/picker/status captures: test_terminal_input checks them.
                                                   'antigravity_1.5.28_menus',
                                                   # agy 1.5.28 slash command, panel and mode captures.
                                                   'antigravity_1.5.28_commands',
                                                   # B1310's agy 1.5.29 task, step-checklist, busy and approval captures.
                                                   'antigravity_1.5.29_tasks',
                                                   # B1359's agy 1.5.30 file and command approvals: test_agy_file_approval
                                                   # checks them.
                                                   'antigravity_1.5.30_approval',
                                                   # B1360's agy 1.5.30 MCP tool choosers: test_agy_mcp_approval
                                                   # checks them, for Claude and Codex too.
                                                   'antigravity_1.5.30_mcp',
                                                   # B1532's agy 1.5.32 URL choosers: test_agy_url_approval checks them.
                                                   'antigravity_1.5.32_url',
                                                   # B1560's agy 1.6.3 Orchestrator footers: test_agy_orchestrator checks
                                                   # them.
                                                   'antigravity_1.6.3_orchestrator',
                                                   # B1642's agy 1.6.4 picker on Orchestrator: test_agy_orchestrator
                                                   # checks them.
                                                   'antigravity_1.6.4_orchestrator_picker',
                                                   # B1226's agy 1.6.3 drafts and queue rows: test_agy_prompt_draft checks them.
                                                   'antigravity_1.6.3_drafts',
                                                   # B1415's agy 1.5.30 composer wrap captures: test_agy_chooser_keys
                                                   # checks them.
                                                   'antigravity_1.5.30_wrap',
                                                   # B1382's agy 1.6.4 command choosers: test_agy_command_request checks
                                                   # them.
                                                   'antigravity_1.6.4_command',
                                                   # B1288's agy 1.6.4 "!" drafts: test_agy_shell_mode checks them.
                                                   'antigravity_1.6.4_shell_mode',
                                                   # B159's usage-limit menus: test_usage_limit_menu checks them.
                                                   'claude_2.1.358_usage_limit',
                                                   # B1334's /permissions menu: test_codex_key_binding checks it.
                                                   'codex_0.177.3_permissions',
                                                   # B1287's shell command drafts: test_codex_shell_mode checks them.
                                                   'codex_0.172.0_shell_mode',
                                                   'codex_0.177.3_shell_mode',
                                                   # B1566's linked worktree trust cards: test_claude_screen_parsers
                                                   # checks them.
                                                   'claude_2.1.358_trust'))
    for path in fixtures:
        # B1175's composer capture postdates the baseline. test_wrapped_draft checks its cursor.
        if path.relative_to(FIXTURES).as_posix() == 'claude_2.1.337_input_draft/task-stop.ansi':
            continue
        # B832 changes status for these new captures. Their expected behavior lives in test_codex_command_center.
        if path.parent.name == 'codex_0.172.0_command_center':
            continue
        # B637's pull-back captures postdate the baseline (B638's steer captures in the same folder are in it).
        # test_codex_queue checks them.
        if path.parent.name == 'codex_0.172.0_queue' and path.stem in B637_CAPTURES:
            continue
        frame = path.read_text(encoding='utf-8')

        def capture(command, **_):
            assert command[1] == 'capture-pane', command[1]
            return SimpleNamespace(stdout=frame)

        now = 10.0

        def clock():
            return now

        with ExitStack() as stack:
            stack.enter_context(patch.object(terminal_input, '_attention_seen', {}))
            stack.enter_context(patch.object(terminal_input, '_login_progress', {}))
            stack.enter_context(patch.object(terminal_input, 'time', SimpleNamespace(monotonic=clock, time=clock)))
            stack.enter_context(patch.object(side_question, '_seen', {}))
            stack.enter_context(patch.object(side_question, 'observe',
                                             partial(side_question.observe, start=lambda _: None, now=now)))
            stack.enter_context(patch.object(prompt_actions, 'uuid', SimpleNamespace(
                uuid4=lambda: SimpleNamespace(hex='fixture'))))
            stack.enter_context(patch.object(prompt_actions, 'ledger', prompt_actions.Ledger(clock=clock)))
            entry = {'id': '%818', 'owner_pid': 1, 'process_start': 1, 'writable': True}
            # B1566: the fake pane has no folder. test_claude_screen_parsers checks the trust card's folder.
            stack.enter_context(patch.object(terminal_input, 'trust_folder_ok', lambda entry, card: True))
            observed = {
                # B1214 names the dialog that numbered_prompt read. The baseline compares the rest with origin/main.
                'choice': {agent: [choice_state.parse(frame, agent), _without_dialog(choice_state.numbered_prompt(frame, agent)),
                                   choice_state.cursor_picker(frame, agent)] for agent in AGENTS},
                'ask': choice_state.ask_current(frame),
                'review': choice_state.ask_review(frame),
                'codex_menu': choice_state.codex_numbered_menu(frame),
                'dialog': [claude_dialog.parse(frame), claude_dialog.tall(frame), claude_dialog.read(entry, frame, capture)],
                'status': {},
            }
            for agent in AGENTS:
                now = 10.0
                pane = dict(entry, id=f'%818{AGENTS.index(agent)}', agent=agent)
                first = terminal_input.live_status(pane, capture)
                now += terminal_input.ATTENTION_DELAY + 1
                statuses = [first, terminal_input.live_status(pane, capture)]
                for status in statuses:
                    # B679: the approval id names one request instance, and its text part ignores trailing spaces.
                    # The baseline masks it and compares the rest of the parser output with origin/main.
                    if (card := status.get('approval')) and card.pop('text_id', None):
                        card['id'] = 'masked'
                    # B967: the approve and reject rows that push and respond_approval share. test_approval_identity
                    # and test_push check them; the baseline compares the rest with origin/main.
                    if card := status.get('approval'):
                        card.pop('answers', None)
                    if agent == 'claude':
                        # B1499: whether the /permissions body is one Claude draws. test_permissions_dialog checks it.
                        if dialog := (status.get('attention') or {}).get('permissions'):
                            dialog.pop('verified', None)
                        for card in (status.get('approval'), status.get('attention')):
                            if card:
                                card.pop('screenPrompt', None)
                                card.pop('screenKeys', None)
                    if agent == 'codex':  # B1334: test_codex_key_binding checks the screen binding.
                        for card in (status.get('approval'), status.get('attention')):
                            if card:
                                card.pop('screenPrompt', None)
                                card.pop('screenKeys', None)
                observed['status'][agent] = statuses
        canonical = json.dumps(observed, sort_keys=True, separators=(',', ':'))
        yield str(path.relative_to(FIXTURES)), hashlib.sha256(canonical.encode()).hexdigest()


class PaneStatusParityTests(unittest.TestCase):
    def test_every_captured_frame_matches_origin_main(self):
        lines = EXPECTED.read_text().splitlines()
        # The first line records the exact source revision. Every other line names a frame.
        self.assertTrue(lines[0].startswith('# origin/main '))
        expected = dict(line.split(' ', 1) for line in lines[1:])
        for frame, digest in fingerprints():
            with self.subTest(frame=frame):
                self.assertEqual(digest, expected.pop(frame, None))
        self.assertEqual(expected, {}, 'Expected results for missing frames')

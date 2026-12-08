"""Regression checks for native quota notices and fresh-session allowance reports."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import agents
import antigravity
import paths
import plan_usage
import quota_notices
import server
from own_time import own_time


class AgentNoticeTests(unittest.TestCase):
    def test_quota_notice_is_preserved_once_in_conversation_order(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(antigravity, 'CACHE', Path(folder)):
            entry = {'id': '%3', 'thread': 'conversation', 'transcript': 'unused', 'writable': True}
            screen = ('⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in\n'
                      '2h47m39s.\nError ID: request-273\n\n> /model\nModel changed\n')
            antigravity.capture_notices(entry, screen)
            antigravity.capture_notices(entry, screen)
            antigravity.capture_notices(entry, screen.replace('request-273', 'request-\n273'))
            antigravity.capture_notices(entry, '> continue\nGenerating…\n')
            notices = antigravity.saved_notices(entry['thread'])
            self.assertEqual(len(notices), 1)
            self.assertIn('2h47m39s.', notices[0]['text'])
            self.assertNotIn('/model', notices[0]['text'])
            cache = Path(folder) / 'notices/conversation.json'
            self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
            records = [(0, {'type': 'USER_INPUT', 'step_index': 270, 'content': 'Original request'}),
                       (1, {'type': 'USER_INPUT', 'step_index': 274, 'content': 'Continue'})]
            snapshot = antigravity.snapshot(entry, lambda text: text, lambda _: records, agents.usage)
            self.assertEqual([message['id'] for message in snapshot['messages']], ['270', 'notice:request-273', '274'])
            self.assertEqual(antigravity.saved_notices('other-conversation'), [])

    def test_quota_countdown_updates_the_same_notice(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(antigravity, 'CACHE', Path(folder)):
            entry = {'thread': 'conversation'}
            antigravity.capture_notices(entry, '⚠ Individual quota reached. Resets in 2h.\nError ID: request-1')
            first = antigravity.saved_notices('conversation')[0]
            antigravity.capture_notices(entry, '⚠ Individual quota reached. Resets in 1h.\nError ID: request-1')
            current = antigravity.saved_notices('conversation')
            self.assertEqual(len(current), 1)
            self.assertEqual(current[0]['time'], first['time'])
            self.assertIn('1h.', current[0]['text'])

    def test_claude_tab_uses_account_windows_and_its_own_context(self):
        with tempfile.TemporaryDirectory() as folder, own_time(agents, time=lambda: 100):
            folder = Path(folder)
            with patch.object(paths, 'CACHE', folder), patch.object(agents, 'METRICS', folder):
                (folder / 'old.json').write_text(json.dumps({'context_window': {'used_percentage': 80},
                    'rate_limits': {'seven_day': {'used_percentage': 98, 'resets_at': 300}}}))
                entry = {'thread': 'new', 'transcript': str(folder / 'empty.jsonl')}
                report = agents.claude_snapshot(entry, lambda text: text)['usage']
                self.assertEqual(report['weekly'], {})
                self.assertIsNone(report['context']['percent'])
                (folder / 'new.json').write_text(json.dumps({'context_window': {'used_percentage': 20}}))
                plan_usage.save('claude', {'reported_at': 90, 'source': 'live', 'session_limit': True, 'windows': [
                    {'label': 'weekly', 'name': 'Current week (Fable)', 'period': 'weekly_scoped', 'percent': 99,
                     'resets_at': 300, 'headline': False, 'severity': 'critical'},
                    {'label': '7d', 'name': 'Current week (all models)', 'period': 'weekly', 'percent': 25,
                     'resets_at': 300, 'headline': True, 'severity': 'normal'},
                    {'label': 'session', 'name': 'Current session', 'period': 'session', 'percent': 0,
                     'resets_at': 200, 'headline': False, 'severity': 'normal'},
                ]})
                report = agents.claude_snapshot(entry, lambda text: text)['usage']
                self.assertEqual(report['context']['percent'], 20)
                self.assertEqual(report['weekly']['percent'], 25)
                self.assertEqual(report['five_hour']['percent'], 0)

    def test_expired_account_allowance_displays_zero(self):
        with tempfile.TemporaryDirectory() as folder, own_time(agents, time=lambda: 100):
            folder = Path(folder)
            with patch.object(paths, 'CACHE', folder), patch.object(agents, 'METRICS', folder):
                plan_usage.save('claude', {'reported_at': 90, 'source': 'live', 'session_limit': True, 'windows': [
                    {'label': '5h', 'name': 'Current session', 'period': 'session', 'percent': 99,
                     'resets_at': 100, 'headline': True, 'severity': 'critical'},
                ]})
                entry = {'thread': 'new', 'transcript': str(folder / 'empty.jsonl')}
                report = agents.claude_snapshot(entry, lambda text: text)['usage']
                self.assertEqual(report['five_hour']['percent'], 0)
                self.assertIsNone(report['five_hour']['resets_at'])
                self.assertEqual(plan_usage.latest('claude')['windows'][0]['percent'], 99)

    def test_claude_native_error_and_terminal_warning_do_not_duplicate(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            transcript = folder / 'chat.jsonl'
            text = "You've hit your session limit · resets 12:20pm (America/New_York)"
            transcript.write_text(json.dumps({'type': 'assistant', 'error': 'rate_limit',
                'isApiErrorMessage': True, 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': text}]}}) + '\n')
            entry = {'agent': 'claude', 'thread': 'conversation', 'transcript': str(transcript)}
            with patch.object(quota_notices, 'CACHE', folder / 'notices'), patch.object(agents, 'METRICS', folder):
                quota_notices.capture(entry, '  ⎿ ' + text + '\n\n❯ continue')
                quota_notices.capture(entry, '  ⎿ ' + text + '\n\n❯ continue')
                result = agents.claude_snapshot(entry, lambda text: text)
                self.assertEqual(len(result['messages']), 1)
                self.assertEqual(result['messages'][0]['kind'], 'notice')
                self.assertEqual(result['messages'][0]['text'], text)

    def test_codex_limit_event_is_displayed_but_other_errors_are_not(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            transcript = folder / 'chat.jsonl'
            text = "You've hit your usage limit. Try again at 5pm."
            events = [{'type': 'event_msg', 'payload': {'type': 'error', 'message': 'Connection reset'}},
                      {'type': 'event_msg', 'payload': {'type': 'error', 'message': text,
                       'codex_error_info': 'UsageLimitExceeded'}}]
            transcript.write_text('\n'.join(json.dumps(event) for event in events))
            entry = {'agent': 'codex', 'thread': 'conversation', 'transcript': str(transcript)}
            with patch.object(quota_notices, 'CACHE', folder / 'notices'):
                quota_notices.capture(entry, '■ ' + text + '\n\n› continue')
                result = server.snapshot(entry)
                self.assertEqual(len(result['messages']), 1)
                self.assertEqual(result['messages'][0]['kind'], 'notice')
                self.assertEqual(result['messages'][0]['text'], text)

    def test_terminal_only_weekly_limit_is_kept_after_it_disappears(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(quota_notices, 'CACHE', Path(folder)):
            entry = {'agent': 'codex', 'thread': 'conversation', 'transcript': str(Path(folder) / 'missing')}
            text = "You've hit your weekly usage limit. Try again next Monday."
            quota_notices.capture(entry, '■ ' + text + '\n\n› Ask Codex to do anything')
            quota_notices.capture(entry, '› Why does it say ' + text)
            messages = server.snapshot(entry)['messages']
            self.assertEqual(len(messages), 1)
            self.assertEqual(messages[0]['text'], text)
            self.assertEqual(quota_notices.saved(dict(entry, thread='other')), [])
            self.assertEqual((Path(folder) / 'codex/conversation.json').stat().st_mode & 0o777, 0o600)

    def test_wrapped_claude_limit_and_user_quoted_text(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(quota_notices, 'CACHE', Path(folder)):
            entry = {'agent': 'claude', 'thread': 'conversation'}
            quota_notices.capture(entry, "❯ You've hit your session limit\n")
            self.assertEqual(quota_notices.saved(entry), [])
            quota_notices.capture(entry, "  ⎿ You've hit your session\n    limit · resets 12:20pm\n\n❯ ")
            self.assertEqual(len(quota_notices.saved(entry)), 1)
            self.assertEqual(quota_notices.identity(quota_notices.saved(entry)[0]['text']),
                             quota_notices.identity("You've hit your session limit · resets 12:20pm"))

    def test_notice_monitor_captures_without_an_open_web_page(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(quota_notices, 'CACHE', Path(folder)):
            entry = {'id': '%1', 'agent': 'claude', 'thread': 'conversation', 'owner_pid': 1, 'writable': True}
            def inspect(item):
                quota_notices.capture(item, "⎿ You're out of extra usage · resets tomorrow\n")
            with patch.object(server, 'sessions', return_value=[entry]), patch.object(server, 'live_status', side_effect=inspect), \
                    patch.object(server.helper_tabs, 'listing_fields', return_value={}), \
                    patch.object(server.review_links, 'observe'), \
                    own_time(server, sleep=Mock(side_effect=StopIteration)):
                with self.assertRaises(StopIteration):
                    server.monitor_notices()
            self.assertEqual(len(quota_notices.saved(entry)), 1)

    def test_notice_monitor_excludes_test_tabs_from_attention_and_coordinator(self):
        test_tab = {'id': '%1', 'agent': 'claude'}
        normal_tab = {'id': '%2', 'agent': 'codex'}
        entries = [test_tab, normal_tab]
        fresh_entries = [dict(entry, writable=True) for entry in entries]
        record = {'kind': 'helper', 'test': {'agent': 'claude'}, 'owner_pane': '%2', 'sent_at': 0}
        options = {'%1': server.helper_tabs.PaneOptions(record)}
        attention = Mock()
        attention.digest_due.return_value = None
        feed = Mock()
        with (
            patch.multiple(server, REVIEW_PARSERS=Mock(), HELPER_CLOSER=Mock(), WORK_WATCHER=Mock(), UPKEEP=Mock()),
            patch.object(server, 'sessions', return_value=entries),
            patch.object(server, 'fresh_sessions', return_value=fresh_entries) as fresh_sessions,
            patch.object(server.helper_tabs, 'read_panes', return_value=options),
            patch.object(server.subprocess, 'run'),
            patch.object(server.review_links, 'observe') as review,
            patch.object(server.attention, 'STORE', attention),
            patch.object(server.coordinator, 'FEED', feed),
            own_time(server, sleep=Mock(side_effect=StopIteration)),
        ):
            with self.assertRaises(StopIteration):
                server.monitor_notices()
            attention.observe.assert_called_once()
            self.assertEqual(attention.observe.call_args.args[0], [normal_tab])
            feed.observe.assert_called_once()
            self.assertEqual(feed.observe.call_args.args[0], [normal_tab])
            self.assertEqual(feed.observe.call_args.kwargs['fresh'](), [fresh_entries[1]])
            self.assertIs(feed.observe.call_args.args[2].keywords['fresh'], fresh_sessions)
            self.assertEqual(review.call_args.args[0], entries)

            with patch.object(server.optimizations, 'enabled', return_value=False):
                with self.assertRaises(StopIteration):
                    server.monitor_notices()
            self.assertEqual(attention.observe.call_args.args[0], entries)
            self.assertEqual(feed.observe.call_args.args[0], entries)
            self.assertEqual(feed.observe.call_args.kwargs['fresh'](), fresh_entries)



class StartupBannerTests(unittest.TestCase):
    CODEX = ('\n  >_ OpenAI Codex (v0.1)\n     ~/proj\n\n  Tip: Visit the Codex\n  community forum\n  (https://x.com\n/c/37).\n\n'
             '› Ask Codex to do anything\n\n  GPT medium · Context…\n')
    AGY = ('      ▄▀▀▄        Antigravity CLI 1.4.0\n     ▀▀▀▀       me@example.com (Pro)\n'
           '    ▀▀▀▀       Gemini (Medium)\n ┃ Verbosity now defaults to medium\n' + '─' * 20 + '\n> \n')

    def test_codex_banner(self):
        import terminal_replies
        text = terminal_replies.banner_text('codex', self.CODEX)
        self.assertTrue(text.startswith('OpenAI Codex (v0.1)\n~/proj'))
        self.assertIn('Tip: Visit the Codex community forum (https://x.com/c/37).', text)
        self.assertNotIn('Ask Codex', text)

    def test_agy_banner_hides_the_account_email(self):
        import terminal_replies
        text = terminal_replies.banner_text('antigravity', self.AGY)
        self.assertIn('Antigravity CLI 1.4.0', text)
        self.assertIn('Verbosity now defaults to medium', text)
        self.assertNotIn('@', text)

    def test_agy_trust_prompt_is_not_a_banner(self):
        import terminal_replies
        fixtures = Path(__file__).with_name('fixtures') / 'antigravity_1.5.25_trust'
        for width in (120, 50, 36):
            with self.subTest(width=width):
                screen = (fixtures / f'trust_{width}.txt').read_text()
                self.assertEqual(terminal_replies.banner_text('antigravity', screen), '')

    def test_agy_banner_after_trusting_folder(self):
        import terminal_replies
        fixtures = Path(__file__).with_name('fixtures') / 'antigravity_1.5.25_trust'
        text = terminal_replies.banner_text('antigravity', (fixtures / 'after_yes_120.txt').read_text())
        self.assertTrue(text.startswith('Antigravity CLI 1.5.25'))
        self.assertIn('Gemini 4 Hydrogen (High)', text)
        self.assertNotIn('@', text)

    def test_agy_trust_folder_name_does_not_start_banner(self):
        import terminal_replies
        fixtures = Path(__file__).with_name('fixtures')
        screen = (fixtures / 'antigravity_1.5.25_trust' / 'trust_50.txt').read_text()
        for folder in ('/workspace/Antigravity CLI 1.5.25', '/workspace/\nAntigravity CLI 1.5.25'):
            with self.subTest(folder=folder):
                self.assertEqual(terminal_replies.banner_text(
                    'antigravity', screen.replace('/workspace/probe', folder)), '')
        older = (fixtures / 'antigravity_1.5.24_trust' / 'trust_50.txt').read_text()
        self.assertEqual(terminal_replies.banner_text('antigravity', older), '')

    def test_agy_banner_requires_exact_header_and_adjacent_logo(self):
        import terminal_replies
        for screen in (
            self.AGY.replace('CLI 1.4.0', 'CLI 1.4.0 notes'),
            self.AGY.replace('Antigravity CLI 1.4.0', '/workspace/Antigravity CLI 1.4.0'),
            '  ▄▀▀▄\n\n  /workspace/\n\n  Antigravity CLI 1.5.25\n',
        ):
            with self.subTest(screen=screen):
                self.assertEqual(terminal_replies.banner_text('antigravity', screen), '')

    def test_agy_full_trust_card_suppresses_a_valid_banner_header(self):
        import terminal_replies
        fixture = Path(__file__).with_name('fixtures') / 'antigravity_1.5.25_trust' / 'trust_50.txt'
        self.assertEqual(terminal_replies.banner_text('antigravity', self.AGY + '\n' + fixture.read_text()), '')

    def test_agy_banner_survives_trust_text_outside_a_card(self):
        import terminal_replies
        fixture = Path(__file__).with_name('fixtures') / 'antigravity_1.5.25_trust' / 'after_yes_120.txt'
        screen = fixture.read_text()
        expected = 'Antigravity CLI 1.5.25\nGemini 4 Hydrogen (High)\n/workspace/probe'
        for text in ('> Explain the prompt "Do you trust the contents of this project?"', '  ❯ No, exit'):
            with self.subTest(text=text):
                self.assertEqual(terminal_replies.banner_text(
                    'antigravity', screen.replace('\n>\n', '\n' + text + '\n')), expected)

    def test_agy_narrow_banner_with_logo_on_preceding_row(self):
        import prompt_actions
        import terminal_replies
        fixture = Path(__file__).with_name('fixtures') / 'antigravity_1.5.25_busy' / 'busy_narrow50.ansi'
        text = terminal_replies.banner_text('antigravity', prompt_actions.plain(fixture.read_text()))
        self.assertTrue(text.startswith('Antigravity CLI 1.5.25'))
        self.assertIn('Gemini 4 Hydrogen (High)', text)
        self.assertNotIn('@', text)

    def test_no_banner_on_other_screens(self):
        import terminal_replies
        self.assertEqual(terminal_replies.banner_text('codex', 'just some output'), '')
        self.assertEqual(terminal_replies.banner_text('claude', self.CODEX), '')

    def test_claude_banner(self):
        import terminal_replies
        screen = (' ▐▛███▛█   Claude Code v2.1\n▝▜██████▀  Sonnet 5.5 · Claude Pro\n'
                  ' ▝▝   ▝▝   /home/user\n\n▎ Using Sonnet 5.5 · /model\n❯ hello\n')
        self.assertEqual(terminal_replies.banner_text('claude', screen),
                         'Claude Code v2.1\nSonnet 5.5 · Claude Pro\n/home/user\nUsing Sonnet 5.5 · /model')


class ReplyCleanupTests(unittest.TestCase):
    def test_wrapped_lines_are_joined_and_footer_dropped(self):
        import terminal_replies as t
        lines = t.added_lines('old\n› ', 'old\n  Model changed to gpt-6\n  medium\n  - one\n  - two\n  GPT medium · Context 9…\n› ')
        self.assertEqual(t.unwrap(lines), 'Model changed to gpt-6 medium\n- one\n- two')

    def test_menus_are_not_kept(self):
        import terminal_replies as t
        screens = iter(['x', 'Where to run?\n 2. Worktree\n enter select · esc back', 'Where to run?\n 2. Worktree\n enter select · esc back'])
        self.assertIsNone(t.record({'id': '%1'}, 'x', lambda entry: next(screens), sleep=lambda s: None))


class AntigravityNarrowPaneTests(unittest.TestCase):
    def test_truncated_mode_hint_is_not_a_draft(self):
        import terminal_input
        self.assertTrue(terminal_input.AGY_MODE_HINT.search('Auto mode: edits & safe c...'))
        self.assertTrue(terminal_input.AGY_MODE_HINT.search('Auto mode: edits & safe commands auto-approved (shift+tab to cycle)'))
        self.assertFalse(terminal_input.AGY_MODE_HINT.search('please review the mode of the build'))


class TabFolderTests(unittest.TestCase):
    def test_codex_folder_follows_the_latest_turn(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'rollout.jsonl'
            path.write_text('{"type":"turn_context","payload":{"turn_id":"a","cwd":"/home/user/one","model":"m"}}\n'
                            '{"type":"event_msg","payload":{}}\n'
                            '{"type":"turn_context","payload":{"turn_id":"b","cwd":"/home/user/two","model":"m"}}\n')
            self.assertEqual(server.codex_cwd({'transcript': str(path)}), '/home/user/two')
            self.assertIsNone(server.codex_cwd({'transcript': str(Path(folder) / 'missing.jsonl')}))


class StickyCdTests(unittest.TestCase):
    def tab(self, moved, agent_now, process='7'):
        from unittest.mock import patch
        entry = {'id': '%9', 'agent': 'claude', 'process_start': process}
        with patch.object(server, 'agent_folder', return_value=agent_now), patch.object(server.shell_log, 'moved', return_value=moved):
            return server.tab_folder(entry)

    def test_cd_holds_while_the_agent_stays_put(self):
        self.assertEqual(self.tab(('/a/proj', 1.0, '/home/u', '7'), '/home/u'), '/a/proj')

    def test_agent_moving_elsewhere_wins(self):
        self.assertEqual(self.tab(('/a/proj', 1.0, '/home/u', '7'), '/b/other'), '/b/other')

    def test_cd_from_an_earlier_process_is_ignored(self):
        self.assertEqual(self.tab(('/a/proj', 1.0, '/home/u', '6'), '/home/u'), '/home/u')

    def test_any_shell_command_fixes_the_folder(self):
        import shell_log
        with tempfile.TemporaryDirectory() as folder, patch_cache(shell_log, folder):
            shell_log.run('%5', 'pwd', folder, '/home/u', '7')
            moved = shell_log.moved('%5')
            self.assertEqual((moved[0], moved[2], moved[3]), (str(Path(folder).resolve()), '/home/u', '7'))


def patch_cache(module, folder):
    from unittest.mock import patch
    return patch.object(module, 'CACHE', Path(folder) / 'shell-cache')


class NarrowPickerTests(unittest.TestCase):
    SCREEN = """Switch Model
  Search:
          ────────────────────
> Gemini 4 Argon        (curren
  Gemini 3.8 Flash
  Effort  ◂     ●━━━━━━━━◉─────
               low    medium
Keyboard: ↑/↓ Navigate  ←/→ Eff
"""

    def test_agy_picker_is_recognised_but_refuses_a_cut_current_marker(self):
        import model_picker
        self.assertTrue(model_picker.picker_open('antigravity', self.SCREEN))
        with self.assertRaisesRegex(model_picker.PickerError, 'too narrow'):
            model_picker.parse_antigravity(self.SCREEN)


class AntigravityPromptTests(unittest.TestCase):
    def test_permission_request_is_rejoined(self):
        import terminal_input
        text = 'Command\n' + '─' * 20 + '\n\nRequesting permission\nfor:\n   touch\n/tmp/x.txt\n\nRun this command?'
        self.assertEqual(terminal_input.reflow_prompt(text), 'Requesting permission for: touch /tmp/x.txt\nRun this command?')

    def test_question_card_uses_only_the_paragraph_above_the_options(self):
        import terminal_input
        screen = ('  beta\n\n' + '─' * 20 + '\n> earlier message\n\n? Which color do you prefer?\n\nQuestion\n' + '─' * 20 +
                  '\n\nQuestion 1/1: Which color do\nyou prefer?\n\n> 1. Red\n  2. Green\n  4. Write-in...\n\n  ↑/↓ Navigate · enter Select ·\nesc to cancel')
        found = terminal_input.menu_question(screen.splitlines())
        self.assertEqual(found['question'], 'Which color do you prefer?')
        self.assertEqual([(o['id'], o['detail']) for o in found['options']], [(1, ''), (2, ''), (4, '')])


class EffortParsingTests(unittest.TestCase):
    def test_agy_slider_with_its_right_end_cut_off(self):
        import model_picker
        bar = '  Effort  ◂     {}\n               low    medium\n'
        self.assertEqual(model_picker.slider_level((bar.format('◉────────○─────')).splitlines()), 'low')
        self.assertEqual(model_picker.slider_level((bar.format('●━━━━━━━━◉─────')).splitlines()), 'medium')
        self.assertIsNone(model_picker.slider_level((bar.format('●━━━━━━━━●━━━━━')).splitlines()))

    def test_claude_effort_line_wrapped_on_a_narrow_pane(self):
        import model_picker
        self.assertEqual(model_picker.claude_effort('  ◐ Medium effort (default)\n  ←/→ to adjust'), 'medium')

    def test_models_with_a_level_in_the_name_have_no_effort(self):
        import model_picker
        self.assertTrue(model_picker.LEVEL_IN_NAME.search('GPT-OSS 120B (Medium)'))
        self.assertFalse(model_picker.LEVEL_IN_NAME.search('Claude Sonnet 5.5'))


class AntigravityPanelAndModelTests(unittest.TestCase):
    def test_full_screen_panels_are_recognised(self):
        import terminal_input
        self.assertTrue(terminal_input.AGY_PANEL.search('  (1–12 of 42 lines)\n  ↑/↓ Scroll · pgup/pgdown Page\n  ctrl+home Top · esc Close'))
        self.assertTrue(terminal_input.AGY_PANEL.search(' general   commands   shortcuts'))
        self.assertFalse(terminal_input.AGY_PANEL.search('> hello\\n  Working...'))

    def test_model_comes_from_the_latest_settings_change_in_history(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'transcript.jsonl'
            path.write_text('{"content":"<USER_SETTINGS_CHANGE>\\nThe user changed setting `Model Selection` from Gemini 4 Argon (Medium) to '
                            'Gemini 3.8 Flash (Low). No need to comment on this change."}\\n')
            self.assertEqual(server.antigravity_model({'transcript': str(path)}, {'reported_at': 0}), 'Gemini 3.8 Flash (Low)')
            self.assertIsNone(server.antigravity_model({'transcript': str(path)}, {'reported_at': time.time() + 60}))


class InsertByTimeTests(unittest.TestCase):
    def test_items_land_before_the_first_later_message_and_bad_stamps_sort_first(self):
        import activity
        messages = [{'id': 'a', 'time': '2026-10-01T10:00:00Z'}, {'id': 'b', 'time': '2026-10-01T12:00:00+00:00'}]
        result = activity.insert_by_time(messages, [{'id': 'x', 'time': '2026-10-01T11:00:00Z'}, {'id': 'y', 'time': 'not a time'},
                                                    {'id': 'z', 'time': '2026-10-01T13:00:00Z'}])
        self.assertEqual([item['id'] for item in result], ['y', 'a', 'x', 'b', 'z'])
        self.assertEqual([m['id'] for m in messages], ['a', 'b'])  # the input is not changed


if __name__ == '__main__':
    unittest.main()

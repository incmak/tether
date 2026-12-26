import unittest_isolated  # noqa: F401
import io
import itertools
import json
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import antigravity_catalog
import catalog
import footer
import server
import terminal_input as terminal

FIXTURES = Path(__file__).with_name('fixtures') / 'antigravity_1.5.28_commands'


class AntigravityCommandDataTests(unittest.TestCase):
    def test_command_json_covers_all_1_5_28_builtins_and_metadata(self):
        data = json.loads((Path(__file__).with_name('antigravity_commands.json')).read_text(encoding='utf-8'))
        self.assertEqual(data['version'], '1.5.28')
        by_name = {item['name']: item for item in data['commands']}
        self.assertEqual(len(by_name), len(data['commands']))
        self.assertNotIn('codesearch', by_name)
        for name in ('usage', 'model', 'effort'):
            self.assertEqual(by_name[name]['opens'], 'native', name)
        for name in ('changelog', 'context', 'diff', 'help', 'tasks'):
            self.assertEqual(by_name[name]['opens'], 'panel', name)
        for name in ('agents', 'artifact', 'config', 'credits', 'feedback', 'hooks', 'mcp',
                     'permissions', 'plugin', 'projects', 'resume', 'rewind', 'skills', 'theme'):
            self.assertEqual(by_name[name]['opens'], 'picker', name)
        for name in ('keybindings', 'open', 'record', 'voice'):
            self.assertEqual(by_name[name]['opens'], 'refused', name)
        for name in ('add-dir', 'btw', 'clear', 'copy', 'exit', 'fork', 'logout', 'remote-control',
                     'rename', 'statusline', 'thinking', 'title', 'goal', 'compact', 'schedule',
                     'browser', 'plan', 'grill-me', 'teamwork', 'learn', 'boost'):
            self.assertEqual(by_name[name]['opens'], 'none', name)
        self.assertEqual(by_name['usage']['aliases'], ['quota'])
        self.assertTrue(by_name['add-dir']['takes_arg'])
        self.assertFalse(by_name['help']['takes_arg'])

    def test_catalog_exposes_version_and_metadata(self):
        result = catalog.catalog('antigravity', '')
        self.assertIn('1.5.28', result['note'])
        by_name = {item['name']: item for item in result['commands']}
        self.assertEqual(by_name['usage']['opens'], 'native')
        self.assertEqual(by_name['usage']['aliases'], ['quota'])
        self.assertEqual(by_name['context']['opens'], 'panel')
        self.assertEqual(by_name['theme']['opens'], 'picker')
        self.assertEqual(by_name['keybindings']['opens'], 'refused')
        self.assertTrue(by_name['rename']['takesArg'])
        self.assertFalse(by_name['clear']['takesArg'])
        self.assertEqual(len(antigravity_catalog.COMMANDS), 47)


class AntigravityRefusedCommandsTests(unittest.TestCase):
    entry = {'id': '%45', 'agent': 'antigravity', 'owner_pid': 45, 'writable': True}

    def test_unsafe_commands_refuse_before_touching_tmux(self):
        for message in ('/keybindings', '/open README.md', '/open', '/record', '/voice', '/voice live', '  /OPEN a.txt'):
            with self.subTest(message=message):
                run = Mock(side_effect=AssertionError('Refused commands must never call tmux'))
                with self.assertRaises(terminal.DraftError) as caught:
                    terminal.submit(self.entry, message, run=run)
                self.assertIn('Antigravity CLI 1.5.28', str(caught.exception))
                run.assert_not_called()


class AntigravityPanelFixturesTests(unittest.TestCase):
    entry = {'id': '%45', 'agent': 'antigravity', 'owner_pid': 45, 'writable': True}
    EXPECTED = {
        'agents': ('Agents', ('Up', 'Down', 'Enter', 'Escape')),
        'artifact': ('Artifacts', ('Up', 'Down', 'Enter', 'Escape')),
        'changelog': ('Changelog', ('Up', 'Down', 'Escape')),
        'config': ('Settings', ('Up', 'Down', 'Left', 'Right', 'Enter', 'Escape')),
        'context': ('Context Usage', ('Up', 'Down', 'Escape')),
        'credits': ('AI Credits', ('Up', 'Down', 'Enter', 'Escape')),
        'diff': ('Diff', ('Up', 'Down', 'Left', 'Right', 'Enter', 'Escape')),
        'effort': ('Set Effort', ('Left', 'Right', 'Enter', 'Escape')),
        'feedback': ('Submit Feedback', ('Up', 'Down', '1', '2', '3', '4', '5', '6', 'Enter', 'Escape')),
        'help': ('Help', ('Up', 'Down', 'Left', 'Right', 'Tab', 'Escape')),
        'hooks': ('Hooks', ('Up', 'Down', 'Enter')),
        'mcp': ('MCP Servers', ('Up', 'Down', 'Enter', 'Escape')),
        'model': ('Switch Model', ('Up', 'Down', 'Left', 'Right', 'Enter', 'Escape')),
        'permissions': ('Permissions', ('Up', 'Down', 'Enter', 'Escape')),
        'plugin': ('Plugins', ('Up', 'Down', 'Left', 'Right', 'Tab', 'Space', 'Enter', 'Escape')),
        'projects': ('Projects', ('Up', 'Down', 'Enter', 'Escape')),
        'resume': ('Conversations', ('Up', 'Down', 'Left', 'Right', 'Tab', 'Enter', 'Escape')),
        'rewind': ('Rewind Conversation', ('Up', 'Down', 'Enter', 'Escape')),
        'skills': ('Skills', ('Up', 'Down', 'Enter', 'Escape')),
        'tasks': ('Tasks', ('Up', 'Down', 'Left', 'Right', 'Enter')),
        'theme': ('Color Scheme', ('Up', 'Down', 'Enter', 'Escape')),
        'usage': ('Models & Quota', ('Up', 'Down', 'Escape')),
    }

    def test_all_22_captured_panels_and_pickers_parse_and_surface_in_live_status(self):
        panels_dir = FIXTURES / 'panels'
        for name, (title, keys) in self.EXPECTED.items():
            for suffix in ('txt', 'ansi'):
                path = panels_dir / f'{name}.{suffix}'
                if not path.exists():
                    continue
                with self.subTest(panel=name, suffix=suffix):
                    styled = path.read_text(encoding='utf-8')
                    plain = terminal.prompt_actions.plain(styled)
                    rows = [line.rstrip() for line in plain.splitlines()]
                    view = terminal.antigravity_panel_view(rows)
                    self.assertIsNotNone(view)
                    self.assertEqual(view['name'], name)
                    self.assertEqual(view['title'], title)
                    self.assertEqual(view['keys'], keys)
                    self.assertEqual(terminal.antigravity_panel(rows), {'name': name, 'keys': keys})

                    def fake_run(argv, **kwargs):
                        assert argv[1] == 'capture-pane'
                        return SimpleNamespace(stdout=styled)

                    with patch.object(terminal, '_attention_seen', {}), \
                            patch.object(terminal, 'current_report', return_value={}):
                        st = terminal._live_status(self.entry, fake_run, plain, styled_screen=styled, read_only=True)
                    self.assertEqual(st['state'], 'Idle')
                    att = st.get('attention')
                    self.assertIsNotNone(att)
                    self.assertEqual(att['reason'], 'panel')
                    self.assertEqual(att['title'], title)
                    self.assertFalse(att['requiresResponse'])
                    self.assertEqual(att['screenKeys'], list(keys))

                    # Allowed key passes; disallowed key refuses.
                    good_key = 'Escape' if 'Escape' in keys else keys[0]
                    terminal.require_antigravity_key_screen(self.entry, good_key, run=fake_run)
                    bad_key = 'Escape' if 'Escape' not in keys else ('Tab' if 'Tab' not in keys else 'Space' if 'Space' not in keys else '1')
                    with self.assertRaises(terminal.AntigravityPanelKeyRefused):
                        terminal.require_antigravity_key_screen(self.entry, bad_key, run=fake_run)

    def test_tampered_panel_footer_refuses_keys(self):
        styled = (FIXTURES / 'panels' / 'theme.txt').read_text(encoding='utf-8')
        broken = styled.replace('esc Cancel', 'esc ???')
        run = lambda argv, **kwargs: SimpleNamespace(stdout=broken)
        with self.assertRaises(terminal.AntigravityScreenUnreadable):
            terminal.require_antigravity_key_screen(self.entry, 'Escape', run=run)

    def test_slash_menu_is_not_a_panel(self):
        rows = [line.rstrip() for line in (FIXTURES / 'slash_menu.txt').read_text(encoding='utf-8').splitlines()]
        self.assertIsNone(terminal.antigravity_panel_view(rows))


class AntigravityModeSwitchingTests(unittest.TestCase):
    def test_mode_screen_reads_all_four_captured_modes(self):
        for mode in ('auto', 'plan', 'default', 'accept-edits'):
            with self.subTest(mode=mode):
                frame = (FIXTURES / 'modes' / f'{mode}.txt').read_text(encoding='utf-8')
                self.assertEqual(footer.antigravity_mode_screen(frame), {'observed': True, 'mode': mode})

    def test_mode_screen_refuses_unknown_mode_and_unreadable_screens(self):
        auto_frame = (FIXTURES / 'modes' / 'auto.txt').read_text(encoding='utf-8')
        unknown = auto_frame.replace('auto · Gemini 4 Neon', 'turbo · Gemini 4 Neon')
        self.assertEqual(footer.antigravity_mode_screen(unknown)['mode_problem'],
                         "Unknown Antigravity mode 'turbo'.")
        with self.assertRaises(RuntimeError) as caught:
            footer.set_antigravity_mode(lambda: footer.antigravity_mode_screen(unknown), lambda: None, 'plan', sleep=lambda _: None)
        self.assertIn('Antigravity CLI 1.6.4', str(caught.exception))

        # Panel open is not a verified mode screen: must refuse naming the checked version.
        panel = (FIXTURES / 'panels' / 'context.txt').read_text(encoding='utf-8')
        self.assertFalse(footer.antigravity_mode_screen(panel)['observed'])
        with self.assertRaises(RuntimeError) as caught2:
            footer.set_antigravity_mode(lambda: footer.antigravity_mode_screen(panel), lambda: None, 'plan', sleep=lambda _: None)
        self.assertIn('Antigravity CLI 1.6.4', str(caught2.exception))

    def test_set_antigravity_mode_cycles_with_btab(self):
        order = ['auto', 'plan', 'default', 'accept-edits']
        frames = [((FIXTURES / 'modes' / f'{m}.txt').read_text(encoding='utf-8')) for m in order]
        state = {'idx': 0, 'presses': 0}

        def read():
            return footer.antigravity_mode_screen(frames[state['idx']])

        def press():
            state['presses'] += 1
            state['idx'] = (state['idx'] + 1) % len(frames)

        self.assertEqual(footer.set_antigravity_mode(read, press, 'accept-edits', sleep=lambda _: None),
                         {'mode': 'accept-edits'})
        self.assertEqual(state['presses'], 3)
        self.assertEqual(footer.set_antigravity_mode(read, press, 'accept-edits', sleep=lambda _: None),
                         {'mode': 'accept-edits'})
        self.assertEqual(state['presses'], 3)

    def frame(self, name):
        return (FIXTURES.parent / 'antigravity_1.6.3_modes' / f'{name}.ansi').read_text(encoding='utf-8')

    def ring(self, frames, target, idx=0):
        """Switch over captured screens in agy's order. Returns the error or None, the presses and the last screen."""
        state = {'idx': idx, 'presses': 0}

        def press():
            state['presses'] += 1
            state['idx'] = (state['idx'] + 1) % len(frames)

        error = None
        try:
            footer.set_antigravity_mode(lambda: footer.antigravity_mode_screen(frames[state['idx']]), press, target,
                                        sleep=lambda _: None)
        except RuntimeError as caught:
            error = str(caught)
        return error, state['presses'], state['idx']

    def test_narrow_pane_reads_the_mode_from_the_hint(self):
        for name, mode in (('idle_auto_50', 'auto'), ('idle_plan_50', 'plan'), ('idle_default_50', 'default'),
                           ('idle_accept_edits_50', 'accept-edits'), ('idle_auto_36', 'auto'), ('idle_plan_36', 'plan'),
                           ('idle_accept_edits_36', 'accept-edits'), ('working_auto_50', 'auto'),
                           ('working_plan_50', 'plan'), ('working_default_50', 'default'),
                           ('working_accept_edits_50', 'accept-edits')):
            with self.subTest(name=name):
                self.assertEqual(footer.antigravity_mode_screen(self.frame(name)), {'observed': True, 'mode': mode})
        hidden = {'observed': False, 'mode': '', 'composer': True}
        for name in ('idle_default_36', 'starting_120'):
            self.assertEqual(footer.antigravity_mode_screen(self.frame(name)), hidden, name)
        # The same words typed as a draft are not the hint: only agy's grey text counts.
        typed = re.sub(r'\x1b\[90m(?=Plan mode: )', '', self.frame('idle_plan_36'))
        self.assertNotEqual(typed, self.frame('idle_plan_36'))
        self.assertEqual(footer.antigravity_mode_screen(typed), hidden)

    def test_status_that_fills_the_pane_under_a_draft(self):
        for width in (35, 36):
            with self.subTest(width=width):
                screen = self.frame(f'draft_accept_edits_{width}')
                self.assertEqual(footer.antigravity_mode_screen(screen), {'observed': True, 'mode': 'accept-edits'})
                self.assertIs(terminal.antigravity_screen_working(terminal.ANSI_SGR.sub('', screen)), False)
                rows = [row.rstrip() for row in terminal.ANSI_SGR.sub('', screen).splitlines() if row.strip()]
                self.assertIsNotNone(terminal._antigravity_composer(rows))
                # Not a known status, or not at the edge of the pane.
                for last in (rows[-1].replace('Neon', 'Nope'), rows[-1].strip()[:-1], ' ' + rows[-1].strip() + ' x'):
                    self.assertIsNone(terminal._antigravity_composer([*rows[:-1], last]))

    def test_narrow_pane_reaches_every_mode_or_stays(self):
        modes = ('auto', 'plan', 'default', 'accept-edits')
        for width in (50, 36):
            frames = [self.frame(f"idle_{mode.replace('-', '_')}_{width}") for mode in modes]
            for start, target in itertools.product(range(4), range(4)):
                with self.subTest(width=width, start=modes[start], target=modes[target]):
                    error, presses, end = self.ring(frames, modes[target], start)
                    if width == 36 and start == 2:  # An empty box proves no mode, so no key goes out.
                        self.assertIn('did not change it', error)
                        self.assertEqual((presses, end), (0, start))
                    elif width == 36 and target == 2:
                        self.assertIn('cannot see default mode in this pane', error)
                        self.assertIn(f'The mode is still {modes[start]}.', error)
                        self.assertEqual((presses, end), (4, start))
                    else:
                        self.assertEqual((error, presses, end), (None, (target - start) % 4, target))

    def test_mode_missing_from_the_ring_ends_on_the_first_mode(self):
        frames = [self.frame(f'idle_{mode}_50') for mode in ('default', 'accept_edits', 'plan')]
        error, presses, end = self.ring(frames, 'auto')
        self.assertEqual((presses, end), (3, 0))
        self.assertIn('Modes found: default, accept-edits, plan. The mode is still default.', error)
        error, presses, _ = self.ring(frames[:1], 'plan')
        self.assertIn('did not react to Shift+Tab. The mode is still default.', error)

    def test_unreadable_screen_after_a_key_says_that_the_mode_may_have_changed(self):
        panel = (FIXTURES / 'panels' / 'context.txt').read_text(encoding='utf-8')
        error, presses, _ = self.ring([self.frame('idle_plan_50'), panel], 'auto')
        self.assertEqual(presses, 1)
        self.assertIn('the mode may have changed', error)

    def test_new_session_is_ready_on_auto_or_a_steady_mode(self):
        def wait(screens):
            """screens: (second it appears, mode). Returns the second at which the wait ends."""
            clock = [0]
            footer.wait_antigravity_modes(
                lambda: {'mode': [mode for at, mode in screens if at <= clock[0]][-1]},
                sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds), now=lambda: clock[0])
            return clock[0]
        self.assertAlmostEqual(wait([(0, ''), (.5, 'default'), (2, 'auto')]), 2, delta=.2)
        self.assertAlmostEqual(wait([(0, ''), (1, 'plan')]), 4, delta=.4)
        self.assertAlmostEqual(wait([(0, '')]), 8, delta=.2)

    def test_footer_that_tether_does_not_know_gets_no_key(self):
        screen = self.frame('idle_default_50')
        self.assertEqual(screen.count('Gemini Neon · medium'), 1)
        for status in ('auto · Gemini Neon · max', 'Press Tab to confirm'):
            with self.subTest(status=status):
                unknown = screen.replace('Gemini Neon · medium', status)
                self.assertEqual(footer.antigravity_mode_screen(unknown), {'observed': False, 'mode': ''})
                self.assertEqual(self.ring([unknown], 'plan')[1], 0)
                error, presses, _ = self.ring([self.frame('idle_plan_50'), unknown], 'auto')
                self.assertEqual(presses, 1)
                self.assertIn('the mode may have changed', error)

    def test_mode_with_an_unknown_name_is_the_reason_of_the_refusal(self):
        turbo = self.frame('idle_default_50').replace('Gemini Neon · medium', 'turbo · Gemini Neon · medium')
        error, presses, end = self.ring([self.frame('idle_plan_50'), turbo], 'auto')
        self.assertIn("Unknown Antigravity mode 'turbo'. The mode is still plan.", error)
        self.assertEqual((presses, end), (2, 0))

    def test_only_a_new_process_is_waited_for(self):
        for age, waits in ((2, 1), (60, 0)):
            with self.subTest(age=age), patch.object(footer, 'wait_antigravity_modes') as wait, \
                    patch.object(server.procinfo, 'start_ms', return_value=(server.time.time() - age) * 1000):
                server._wait_new_agy_modes({'process_start': '1'})
                self.assertEqual(wait.call_count, waits)
        with patch.object(footer, 'wait_antigravity_modes') as wait:
            server._wait_new_agy_modes({})
            wait.assert_not_called()

    def test_api_mode_route_supports_antigravity(self):
        entry = {'id': '%45', 'agent': 'antigravity', 'owner_pid': 45, 'writable': True, 'thread': 't1'}
        frames = [(FIXTURES / 'modes' / 'auto.txt').read_text(encoding='utf-8'),
                  (FIXTURES / 'modes' / 'plan.txt').read_text(encoding='utf-8')]
        idx = {'i': 0}

        def fake_capture(*args, **kwargs):
            return frames[idx['i']]

        def fake_run(argv, **kwargs):
            if argv[1] == 'send-keys' and argv[-1] == 'BTab':
                idx['i'] = 1
            return SimpleNamespace(stdout='', returncode=0)

        responses = []
        raw = json.dumps({'session': '%45', 'thread': 't1', 'mode': 'plan'}).encode()
        handler = server.Handler.__new__(server.Handler)
        handler.command = 'POST'
        handler.path = '/mobile/api/mode'
        handler.headers = {'X-Codex-Mobile': '1', 'Origin': 'http://127.0.0.1', 'Host': '127.0.0.1',
                           'Content-Length': str(len(raw))}
        handler.rfile = io.BytesIO(raw)
        handler.deny = lambda: False
        handler.respond = lambda code, body: responses.append((code, body))
        with patch.object(server, 'choose', return_value=entry), \
                patch.object(server, 'verify'), \
                patch('terminal_input.prompt_draft', return_value=[]), \
                patch.object(server, 'capture', side_effect=fake_capture), \
                patch.object(server.subprocess, 'run', side_effect=fake_run), \
                patch.object(footer.time, 'sleep'):
            handler.do_POST()
        self.assertEqual(responses, [(200, {'mode': 'plan'})])


if __name__ == '__main__':
    unittest.main()

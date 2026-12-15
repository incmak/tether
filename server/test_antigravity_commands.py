import unittest_isolated  # noqa: F401
import io
import json
from pathlib import Path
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
        self.assertIn('Antigravity CLI 1.5.31', str(caught.exception))

        # Panel open is not a verified mode screen: must refuse naming 1.5.31.
        panel = (FIXTURES / 'panels' / 'context.txt').read_text(encoding='utf-8')
        self.assertFalse(footer.antigravity_mode_screen(panel)['observed'])
        with self.assertRaises(RuntimeError) as caught2:
            footer.set_antigravity_mode(lambda: footer.antigravity_mode_screen(panel), lambda: None, 'plan', sleep=lambda _: None)
        self.assertIn('Antigravity CLI 1.5.31', str(caught2.exception))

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

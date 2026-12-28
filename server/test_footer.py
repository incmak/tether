"""footer.parse reads one styled capture of Claude's bottom area; no tmux needed."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import re
from pathlib import Path
import tempfile
import unittest
import json
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import choice_state
import footer
import terminal_input
import server

DIM, UNDIM = '\x1b[2m', '\x1b[22m'
MODE_SCREENS = Path(__file__).parent / 'fixtures' / 'claude_2.1.337_modes'


def screen(prompt, above='', below=''):
    rule = '─' * 80
    return '\n'.join(x for x in [above, rule, prompt, rule, below] if x != '')


class FooterTests(unittest.TestCase):
    def test_wrapped_paste_notice_at_phone_and_desktop_widths(self):
        for width, hint in ((30, ['paste again to', 'expand']),
                            (44, ['paste again to', 'expand']),
                            (80, ['paste again to', 'expand']),
                            (80, ['paste again to expand'])):
            for context in ([], ['5% until auto-compact']):
                with self.subTest(width=width, context=context):
                    rows = [text.rjust(width - 8) for text in context]
                    rows += [text.rjust(width - 9) for text in hint]
                    capture = '\n'.join(rows + ['─' * width, '❯ [Pasted text #1 +20 lines]', '─' * width])
                    self.assertEqual(footer.parse(capture)['notices'], context)

    def test_paste_hint_never_becomes_status_or_notice(self):
        status = 'Haiku 5.5 | ctx 0% (0k/1000k) | claude-1000'
        for hint in ('paste again to expand', 'PASTE AGAIN TO EXPAND'):
            for above, below in (('', '  ' + status + '\n  ' + hint),
                                 (' ' * 40 + hint, '  ' + status),
                                 ('', '  ' + hint + '\n  ' + status),
                                 ('', '  ' + hint)):
                with self.subTest(above=above, below=below):
                    result = footer.parse(screen('❯', above, below))
                    self.assertEqual(result['notices'], [])
                    self.assertEqual(result['status'], status if status in below else '')

    def test_short_indented_notice_continuations(self):
        for width in (30, 44, 80):
            with self.subTest(width=width):
                # The continuation has fewer than 12 spaces in a 30-column pane.
                rows = ['✔ Update installed ·', '/restart to apply']
                capture = '\n'.join(text.rjust(width - 2) for text in rows)
                result = footer.parse(screen('❯', capture).replace('─' * 80, '─' * width))
                self.assertEqual(result['notices'], ['✔ Update installed · /restart to apply'])
                self.assertEqual(result['update'], '✔ Update installed · /restart to apply')

    def test_notice_boundaries_and_wrapped_effort(self):
        rows = ['5% until auto-compact', 'paste again to', 'expand', '◐ medium ·', '/effort']
        result = footer.parse(screen('❯', '\n'.join(' ' * 15 + text for text in rows)))
        self.assertEqual(result['notices'], ['5% until auto-compact'])
        self.assertEqual(result['effort'], 'medium')
        for first, second in (('All done.', 'paste again to expand'),
                              ('First phrase ·', 'another notice'),
                              ('some hint', '5% until auto-compact'),
                              ('some hint', '✔ Update installed · /restart'),
                              ('some hint', '◎ /goal active (10h)'),
                              ('some hint', '⚠ Context low'),
                              ('new task? /clear to save 150.8k tokens', 'paste again to expand')):
            with self.subTest(first=first, second=second):
                result = footer.parse(screen('❯', ' ' * 15 + first + '\n' + ' ' * 15 + second))
                self.assertEqual(result['notices'], [first] if second.startswith('◎') or second == 'paste again to expand' else [first, second])

    def test_wrapped_context_and_clear_notices(self):
        for width in (30, 44, 80):
            with self.subTest(width=width):
                rows = ['5% until', 'auto-compact', 'new task? /clear to', 'save 150.8k tokens']
                capture = '\n'.join(text.rjust(width - 2) for text in rows)
                result = footer.parse(screen('❯', capture).replace('─' * 80, '─' * width))
                self.assertEqual(result['notices'], ['5% until auto-compact', 'new task? /clear to save 150.8k tokens'])

    def test_join_precedes_splitting_notices_on_the_same_row(self):
        rows = ['5% until auto-compact   paste again to', 'expand']
        result = footer.parse(screen('❯', '\n'.join(' ' * 15 + text for text in rows)))
        self.assertEqual(result['notices'], ['5% until auto-compact'])

    def test_notice_style_changes_prevent_joining(self):
        for style in ('\x1b[22m', '\x1b[38;5;2m', '\x1b[38;2;2;0;2m'):
            with self.subTest(style=style):
                rows = '\x1b[2m' + ' ' * 15 + 'some hint\n' + style + ' ' * 15 + 'another notice\x1b[0m'
                self.assertEqual(footer.parse(screen('❯', rows))['notices'], ['some hint', 'another notice'])
        rows = '\x1b[2;38;5;2m' + ' ' * 15 + 'paste again to\n' + ' ' * 15 + 'expand\x1b[0m'
        self.assertEqual(footer.parse(screen('❯', rows))['notices'], [])

    def test_question_picker_is_not_the_footer(self):
        # AskUserQuestion: the cursor row starts with ❯ like the input box. The model pill showed "4. Chat about this".
        screen = '\n'.join(['● Merge now?', '', '  1. Merge now', '  2. Wait', '❯ 3. 344', '', '─' * 40, '  4. Chat about this', '',
                             'Enter to select · ↑/↓ to navigate · ctrl+g to edit in Vim · Esc to cancel'])
        result = footer.parse(screen)
        self.assertEqual((result['status'], result['notices'], result['suggestion']), ('', [], ''))

    def test_typed_numbered_list_is_still_the_input(self):
        screen = '\n'.join(['─' * 40, '❯ 1. fix the login', '─' * 40, '  claude-opus · 10% context'])
        self.assertEqual(footer.parse(screen)['status'], 'claude-opus · 10% context')

    def test_suggestion_effort_and_mode(self):
        r = footer.parse(screen('❯ ' + DIM + 'send it to saidee on chat' + UNDIM, ' ' * 60 + '◐ medium · /effort',
                                '  Opus 5.5 | ctx 16% | 7d 60% | example-project\n  ⏵⏵ auto mode on (shift+tab to cycle) · 2 shells'))
        self.assertEqual(r['suggestion'], 'send it to saidee on chat')
        self.assertEqual(r['effort'], 'medium')
        self.assertTrue(r['status'].startswith('Opus 5.5'))
        self.assertEqual(r['mode'], '⏵⏵ auto mode on')
        self.assertEqual(r['tasks'], ['2 shells'])
        self.assertEqual(r['update'], '')

    def test_typed_text_and_placeholders_are_not_suggestions(self):
        self.assertEqual(footer.parse(screen('❯ hello'))['suggestion'], '')
        self.assertEqual(footer.parse(screen('❯ ' + DIM + 'Try "edit <filepath> to..."' + UNDIM))['suggestion'], '')
        self.assertEqual(footer.parse(screen('❯ ' + DIM + 'Press up to edit queued messages' + UNDIM))['suggestion'], '')

    def test_update_notice_and_agents(self):
        r = footer.parse(screen('❯ ', ' ' * 50 + '4% until auto-compact   Update installed · /restart to apply',
                                '  Opus 5.5 | ctx 5%\n  ⏵⏵ auto mode on\n  ● main\n  ◯ general-purpose  Find the bug  47m 11s · ↓ 142.0k tokens'))
        self.assertEqual(r['notices'], ['4% until auto-compact', 'Update installed · /restart to apply'])
        self.assertEqual(r['update'], 'Update installed · /restart to apply')
        self.assertEqual([a['name'] for a in r['agents']], ['main', 'general-purpose'])
        self.assertEqual(r['agents'][1]['task'], 'Find the bug')
        self.assertTrue(r['agents'][1]['detail'].startswith('47m'))

    def test_narrow_pane_agent_row_is_not_a_notice(self):
        r = footer.parse(screen('❯ ', '', '  ⏵⏵ auto mode on (shift+tab to\n  ● main\n  ◯ general-purpose 1m 59s · ↓\n  ◯ general-purpose  1m 59s · ↓'))
        self.assertEqual(r['notices'], [])
        self.assertEqual([a['name'] for a in r['agents']], ['main', 'general-purpose', 'general-purpose'])
        self.assertEqual(r['agents'][1]['task'], '1m 59s · ↓')

    def test_goal_is_split_from_update(self):
        r = footer.parse(screen('❯ ', ' ' * 30 + '◎ /goal active (10h) · ✔ Update installed · /restart to apply',
                                '  Opus 5.5 | ctx 5%\n  ⏵⏵ auto mode on (shift+tab to cycle) · ⧉ 2 · 1 monitor'))
        self.assertEqual(r['goal'], '10h')
        self.assertEqual(r['update'], '✔ Update installed · /restart to apply')
        self.assertEqual(r['tasks'], ['1 monitor'])
        self.assertEqual(r['ide'], '2')

    def test_spinner_running_tool_and_heads_up(self):
        above = '\n'.join(['● Running the tests · 2m 55s', '  ⎿  $ npm test (2m 54s)', '',
                           '✻ Scampering… (7m 31s · ↓ 23.0k tokens)', '  ⎿  Tip: something', '',
                           '✦ Heads up · The gate skips database tests,', '  so a pass proves little.',
                           '  1: Learn more   2: Knew this already   0: Dismiss'])
        r = footer.parse(screen('❯ ', above))
        self.assertEqual(r['spinner'], {'verb': 'Scampering…', 'detail': '7m 31s · ↓ 23.0k tokens'})
        self.assertEqual(r['running']['title'], 'Running the tests')
        self.assertTrue(r['running']['command'].startswith('npm test'))
        self.assertEqual(r['heads_up']['text'], 'Heads up · The gate skips database tests, so a pass proves little.')
        self.assertEqual([o['key'] for o in r['heads_up']['options']], ['1', '2', '0'])

    def test_running_tool_while_its_dot_blinks_off(self):
        above = '\n'.join(['  Merging lanes and running checks · 39s', '  ⎿  $ set -e; git merge lane/x', '',
                           '✻ Newspapering… (53s · ↓ 1.2k tokens)'])
        r = footer.parse(screen('❯ ', above))
        self.assertEqual(r['running']['title'], 'Merging lanes and running checks')
        self.assertEqual(r['running']['command'], 'set -e; git merge lane/x')
        wrapped = '\n'.join(['● Reading the footer · 2s', '  ⎿  $', '     CJ=/tmp/x; curl -s', '     (ctrl+b ctrl+b (twice) to run in background)', '',
                             '✻ Newspapering… (53s · ↓ 1.2k tokens)'])
        self.assertEqual(footer.parse(screen('❯ ', wrapped))['running']['command'], 'CJ=/tmp/x; curl -s')

    def test_running_tool_with_a_wrapped_title(self):
        # A narrow pane (a phone-sized terminal) wraps the title. The second line alone is not the title.
        for dot in ('● ', '  '):
            above = '\n'.join(['', dot + 'Testing wrapper stops a run with no', '  output for 1 min · 19s', '  ⎿  $ python3 -m unittest test_x',
                               '', '✻ Deciphering… (1m 20s · ↓ 2k tokens)'])
            r = footer.parse(screen('❯ ', above))
            self.assertEqual(r['running'], {'title': 'Testing wrapper stops a run with no output for 1 min', 'elapsed': '19s', 'command': 'python3 -m unittest test_x'})

    def test_running_tool_call_shape(self):
        # Claude Code also shows a running call as "Bash(command)" with the time on its own line under the output.
        for dot in ('● ', '  '):
            above = '\n'.join(['', dot + 'Bash(echo "line one of output"; timeout 7 tail', '      -f /dev/null; tmux capture-pane', '      | head -40)',
                               '  ⎿  line one of output', '     … +10 lines (ctrl+o to expand)', '     (1m 43s · timeout 8m 20s)',
                               '     (ctrl+b ctrl+b (twice) to run in background)', '', '✻ Razzle-dazzling… (4m 15s · ↓ 9.7k tokens)'])
            r = footer.parse(screen('❯ ', above))
            self.assertEqual(r['running'], {'title': 'Bash', 'elapsed': '1m 43s', 'command': 'echo "line one of output"; timeout 7 tail -f /dev/null; tmux capture-pane | head -40'})
        short = '\n'.join(['', '  Bash(sleep 5)', '  ⎿  Running…', '     (6s)', '', '✻ Razzle-dazzling… (4m 15s · ↓ 9.7k tokens)'])
        self.assertEqual(footer.parse(screen('❯ ', short))['running'], {'title': 'Bash', 'elapsed': '6s', 'command': 'sleep 5'})
        finished = '\n'.join(['', '● Bash(ls)', '  ⎿  a.txt', '', '✻ Razzle-dazzling… (4m 15s · ↓ 9.7k tokens)'])
        self.assertIsNone(footer.parse(screen('❯ ', finished))['running'])

    def test_permission_denied_note_before_the_command(self):
        above = '\n'.join(['● Testing wrapper stops a run with no output for 1 min · 19s', '  ⎿  1 action not run · permission denied',
                           '     Reason: Runs a script outside the repo', '  ⎿  $ python3 x', '', '✻ Deciphering… (1m 20s · ↓ 2k tokens)'])
        r = footer.parse(screen('❯ ', above))
        self.assertEqual(r['running']['command'], 'python3 x')
        self.assertEqual(r['denied'], {'text': '1 action not run · permission denied', 'reason': 'Runs a script outside the repo'})
        self.assertIsNone(footer.parse(screen('❯ ', above.replace('✻ Deciphering… (1m 20s · ↓ 2k tokens)', '✻ Baked for 2m')))['denied'])

    def test_heads_up_card_states(self):
        card = lambda *rows: footer.parse(screen('❯ ', '\n'.join(['● Done.', ''] + list(rows))))['heads_up']
        making = card('✦ Making your page (a minute or two) · Claude keeps working…')
        self.assertEqual((making['state'], making['options']), ('making', []))
        ready = card('✦ Learning page ready', '  https://claude.ai/artifact/abc123', '  1: Helpful   2: Not helpful   3: Didn’t read')
        self.assertEqual((ready['state'], ready['url'], [o['key'] for o in ready['options']]), ('ready', 'https://claude.ai/artifact/abc123', ['1', '2', '3']))
        failed = card('✦ Couldn’t write that page · 0: OK')
        self.assertEqual((failed['state'], failed['text'], failed['options']), ('failed', 'Couldn’t write that page', [{'key': '0', 'label': 'OK'}]))
        # Taller than the screen: the key line is cut off, so the keys come from the state.
        explained = card('✦ Heads up · The test skipped the editor,', '  so it may not match.', '', '  The PDF test skipped the editor',
                         '  - You asked for a test on real PDFs. The result', '    was 0 of 84.', '  - A real path has four steps.', '↓ 3 more')
        self.assertEqual(explained['state'], 'explained')
        self.assertEqual(explained['text'], 'Heads up · The test skipped the editor, so it may not match.')
        self.assertEqual(explained['detail'], ['The PDF test skipped the editor', '- You asked for a test on real PDFs. The result was 0 of 84.', '- A real path has four steps.'])
        self.assertEqual([o['label'] for o in explained['options']], ['Understood', 'Chat in main session', 'Dismiss'])
        self.assertEqual(explained['more'], 3)

    def test_explained_card_gets_the_full_text_and_the_chat_note(self):
        import json, tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder)
            (store / 'cc-plugin-you-should-know_builtin-x.json').write_text(json.dumps({'sessions': [
                {'id': 'other', 'view': {'kind': 'explained', 'line': 'Nope.', 'text': 'x'}},
                {'id': 'thread-1', 'tag': 'Heads up', 'view': {'kind': 'explained', 'line': 'The test skipped the editor.', 'text': '**Title**\n\n* one\n* two'}}]}))
            card = {'text': 'Heads up · The test skipped the editor.', 'state': 'explained', 'detail': ['Title'], 'options': []}
            full = footer.card_note(card, 'thread-1', store)
            self.assertEqual(full['full'], '**Title**\n\n* one\n* two')
            self.assertEqual(full['note'], 'Here is a note offered by a side agent:\n\n> Heads up · The test skipped the editor.\n>\n> **Title**\n>\n> * one\n> * two\n\n')
            self.assertNotIn('full', footer.card_note(card, 'other', store))
            self.assertNotIn('full', footer.card_note(dict(card, state='offer'), 'thread-1', store))

    def test_scrolled_explained_card_without_headline(self):
        rows = ['· Concocting… (19s · ↓ 1.3k tokens)',
                '  - Switching signs example-host in to a different                      [-]',
                '    account for every session.',
                '  - Switch only when no job runs.', '',
                '  1: Understood   2: Chat in main session   0: Dismiss', '↑ 5 more']
        card = footer.parse(screen('❯ ', '\n'.join(rows)))['heads_up']
        self.assertEqual(card['detail'], ['- Switching signs example-host in to a different account for every session.', '- Switch only when no job runs.'])
        self.assertEqual((card['more'], card['clipped'], [o['key'] for o in card['options']]), (5, True, ['1', '2', '0']))
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'cc-plugin-you-should-know_builtin-x.json').write_text(json.dumps({'sessions': [
                {'id': 't', 'tag': 'Heads up', 'view': {'kind': 'explained', 'line': 'Switching can stop jobs.', 'text': '* a'}}]}))
            full = footer.card_note(card, 't', Path(folder))
            self.assertEqual((full['text'], full['full']), ('Heads up · Switching can stop jobs.', '* a'))
        self.assertIsNone(footer.parse(screen('❯ ', '\n'.join(['● Reply.', '  1: Yes   2: No', '↑ 5 more'])))['heads_up'])

    def test_scrolled_card_in_a_narrow_pane_drops_dismiss(self):
        # A 50-column pane has no room for "0: Dismiss"; the card scrolls both ways.
        rows = ['✻ Brewed for 1m 0s · done 2:36 PM', '    a Monitor or /loop).                      [-]', '',
                '  1: Understood   2: Chat in main session', '↑ 23 more · ↓ 1 more']
        card = footer.parse(screen('❯ ', '\n'.join(rows)))['heads_up']
        self.assertEqual((card['more'], [o['key'] for o in card['options']]), (23, ['1', '2', '0']))

    def test_scrolled_card_with_a_notice_under_it(self):
        rows = ['  - Check one build.', '', '  1: Understood   2: Chat in main session   0: Dismiss', '↑ 17 more',
                ' ' * 57 + '2% until auto-compact']
        r = footer.parse(screen('❯ ', '\n'.join(rows)))
        self.assertEqual((r['heads_up']['more'], r['heads_up']['detail']), (17, ['- Check one build.']))
        self.assertIn('2% until auto-compact', r['notices'])

    def test_an_old_card_above_newer_output_is_not_shown(self):
        r = footer.parse(screen('❯ ', '\n'.join(['✦ Making your page (a minute or two) · Claude keeps working…', '', '● Later reply.'])))
        self.assertIsNone(r['heads_up'])

    def test_spinner_with_several_words(self):
        r = footer.parse(screen('❯ ', '● Compacting conversation… (8s · ↓ 3 tokens)'))
        self.assertEqual(r['spinner'], {'verb': 'Compacting conversation…', 'detail': '8s · ↓ 3 tokens'})

    def test_idle_screen_has_no_live_parts(self):
        r = footer.parse(screen('❯ ', '● Running the tests · 2m 55s\n  ⎿  $ npm test'))
        self.assertIsNone(r['spinner']); self.assertIsNone(r['running']); self.assertIsNone(r['heads_up'])

    def test_no_prompt(self):
        self.assertEqual(footer.parse('plain shell $')['suggestion'], '')



class HeadsUpRegressionTests(unittest.TestCase):
    """Small, public-text copies of the captured and synthetic footer shapes."""

    def test_named_input_border_requires_a_bottom_rule(self):
        for border in (' Feature tethe… ─', ' skills investigat… ─', '── app-for-tmux ─'):
            with self.subTest(border=border):
                capture = '\n'.join([border, '❯', '─' * 17, '  Opus 5.5 | c…', '  ⏵⏵ auto mode'])
                self.assertEqual(footer.parse(capture)['status'], 'Opus 5.5 | c…')
                self.assertEqual(footer.parse(capture.replace('─' * 17, 'plain reply'))['status'], '')
        self.assertEqual(footer.parse('A transcript mentions ─ in a sentence\n❯ sent text\nplain reply')['status'], '')
        picker = screen('❯', below='  Old model') + '\n' + screen('❯ 1. Pick', below='Enter to select · ↑/↓ to navigate')
        self.assertIs(footer.parse(picker)['observed'], False)

    def test_observed_distinguishes_missing_input_from_empty_footer(self):
        result = footer.parse('✦ Heads up · Check one build.\n  1: Understood\n↑ 17 more')
        self.assertIs(result.get('observed'), False)
        self.assertIsNone(result['heads_up'])
        self.assertEqual(result['notices'], [])
        self.assertIs(footer.parse(screen('❯'))['observed'], True)

    def test_adjacent_actions_and_wrapped_labels_fill_all_state_keys(self):
        for headline in ('✦ Heads up · Check one build.\n\n  - Check one build.\n', '  - Check one build.\n'):
            for actions in ('  1: Understood   2: Chat in main session\n  0: Dismiss',
                            '  1: Unde\n  rstood', '  1: Understood',
                            '  1: Understood   2: Chat in main\n  session\n  0: Dismiss'):
                with self.subTest(headline=headline, actions=actions):
                    card = footer.parse(screen('❯', headline + '\n' + actions + '\n↑ 108 more · ↓ 6…'))['heads_up']
                    self.assertIsNotNone(card)
                    self.assertEqual(card['state'], 'explained')
                    self.assertEqual([(item['key'], item['label']) for item in card['options']], footer.CARD_KEYS['explained'])
                    self.assertEqual(card['more'], 108)
        for state, headline in (('offer', '✦ Heads up · Check one build.'), ('ready', '✦ Learning page ready')):
            actions = '\n'.join(f'  {key}: {label}' for key, label in footer.CARD_KEYS[state][:2])
            card = footer.parse(screen('❯', headline + '\n' + actions))['heads_up']
            self.assertEqual(card['state'], state)
            self.assertEqual([(item['key'], item['label']) for item in card['options']], footer.CARD_KEYS[state])
        self.assertIsNone(footer.parse(screen('❯', '  - Reply.\n  1: Yes\n  2: No\n↑ 5 more'))['heads_up'])

    def test_visible_headline_outside_40_lines_keeps_card_and_bounded_tools(self):
        above = ['● Running tests · 2s', '  ⎿  $ npm test', '✻ Working… (2s · ↓ 3 tokens)',
                 '✦ Heads up · Check one build.', '']
        above += [f'  - Detail {index:02d}.' for index in range(42)] + ['↓ 17 more']
        result = footer.parse(screen('❯', '\n'.join(above)))
        self.assertIsNotNone(result['heads_up'])
        self.assertEqual(result['heads_up']['text'], 'Heads up · Check one build.')
        self.assertEqual((result['heads_up']['state'], result['heads_up']['more']), ('explained', 17))
        self.assertIsNone(result['spinner'])
        self.assertIsNone(result['running'])

    def test_short_indented_notices_keep_full_and_clipped_cards(self):
        for headline in ('✦ Heads up · Check one build.\n\n', ''):
            for indent in (4, 7, 10, 12, 57):
                with self.subTest(headline=headline, indent=indent):
                    rows = headline + '  - Check one build.\n\n  1: Understood\n↑ 17 more\n'
                    notice = 'new task? /clear to save 150.8k tokens'
                    result = footer.parse(screen('❯', rows + ' ' * indent + notice))
                    self.assertIsNotNone(result['heads_up'])
                    self.assertEqual(result['notices'], [notice])
        rows = '✦ Heads up · Check one build.\n  1: Learn more\n    Unrelated output'
        self.assertIsNone(footer.parse(screen('❯', rows))['heads_up'])

    def stored_fragment(self, kind='explained', thread='thread-1', capture=None):
        if capture is None:
            capture = screen('❯', '    detail.  [-]\n\n↑ 108 more · ↓ 6…')
        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder)
            path = store / 'cc-plugin-you-should-know_builtin-test.json'
            content = json.dumps({'sessions': [{'id': thread, 'tag': 'Heads up',
                'view': {'kind': kind, 'line': 'Check one build.', 'text': '* Check the build.'}}]})
            path.write_text(content)
            handler = server.Handler.__new__(server.Handler)
            handler.path = '/mobile/api/footer?session=%25fixture'
            handler.deny = lambda: False
            replies = []
            handler.respond = lambda status, data: replies.append((status, data))
            with patch.object(server, 'choose', return_value={'agent': 'claude', 'id': '%fixture', 'thread': 'thread-1'}), \
                    patch.object(server, 'capture', return_value=capture) as read, \
                    patch.object(server.claude_hooks, 'overlay', side_effect=lambda config, result, **kwargs: result), \
                    patch.object(footer, 'CARD_STORE', store):
                handler.do_GET()
            read.assert_called_once()
            self.assertEqual(path.read_text(), content, 'Store recovery must stay read-only')
            self.assertEqual(replies[0][0], 200)
            return replies[0][1]['heads_up']

    def test_current_explained_store_restores_only_a_visible_fragment(self):
        for fragment in ('    detail.  [-]\n\n↑ 108 more · ↓ 6…', '  1: U…'):
            with self.subTest(fragment=fragment):
                card = self.stored_fragment(capture=screen('❯', fragment))
                self.assertIsNotNone(card)
                self.assertEqual((card['state'], card['text'], card['full']), ('explained', 'Heads up · Check one build.', '* Check the build.'))
                self.assertEqual([item['key'] for item in card['options']], ['1', '2', '0'])
        self.assertIsNone(self.stored_fragment(capture=screen('❯', '● Done.')))
        self.assertIsNone(self.stored_fragment(capture=screen('❯', '  1: U…\n● Later reply.')))
        self.assertIsNone(self.stored_fragment(capture=screen('❯', '  1: Undo the change')))
        self.assertIsNone(self.stored_fragment(capture='  1: U…\n↑ 17 more'))

    def test_dismissed_or_other_kind_store_entry_never_restores(self):
        for kind in ('dismissed', 'offer', 'making', 'ready'):
            with self.subTest(kind=kind):
                self.assertIsNone(self.stored_fragment(kind=kind))

    def test_other_thread_store_entry_never_restores(self):
        self.assertIsNone(self.stored_fragment(thread='other-thread'))

    def test_offer_at_80_columns_still_parses(self):
        capture = screen('❯', '✦ Heads up · Check one build.\n  1: Learn more   2: Knew this already   0: Dismiss')
        card = footer.parse(capture)['heads_up']
        self.assertEqual((card['state'], card['text']), ('offer', 'Heads up · Check one build.'))
        self.assertEqual([item['key'] for item in card['options']], ['1', '2', '0'])

    def test_named_border_full_footer_preserves_all_fields(self):
        rows = '\n'.join(['✦ Heads up · Check one build.', '  1: Learn more   2: Knew this already   0: Dismiss',
                          '            ◎ /goal active (10h)', '            2% until auto-compact'])
        capture = screen('❯', rows, '  Opus 5.5 | ctx 16%\n  ⏵⏵ auto mode on · 1 monitor\n  ● main\n  ◯ helper  Check build  1m')
        result = footer.parse(capture.replace('─' * 80, ' Feature investigation for the selected session ─', 1))
        for key in ('goal', 'notices', 'status', 'agents', 'heads_up', 'tasks', 'mode'):
            with self.subTest(key=key):
                self.assertEqual(result[key], footer.parse(capture)[key])
        self.assertEqual(result['goal'], '10h')
        self.assertEqual(result['notices'], ['2% until auto-compact'])
        self.assertEqual(len(result['agents']), 2)
        self.assertIs(result['observed'], True)


class CodexFooterTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.folder = Path(self.directory.name)
        self.fixture = Path(__file__).parent / 'fixtures'
        self.patches = [patch.object(server, 'RATES_FILE', self.folder / 'rates.json'),
                        patch.object(server, 'recent_rates', return_value=([], None)),
                        patch.object(server, 'capture', return_value='')]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def rollout(self):
        state = server.codex_state()
        for index, line in enumerate((self.fixture / 'codex_footer.jsonl').read_text().splitlines()):
            server.codex_consume(state, index, json.loads(line))
        return state

    def report(self, state):
        return footer.codex(server.codex_metrics({'id': '%fixture'}, state['usage'], state['model'], state['effort'], state['credits'],
                                                 tier=state.get('tier', '')))

    def test_rollout_exact_context_rates_effort_and_credits(self):
        result = self.report(self.rollout())
        self.assertEqual((result['model'], result['effort']), ('gpt-6.1-sol', 'high'))
        self.assertAlmostEqual(result['context']['percent'], 128537 / 475000 * 100)
        self.assertEqual(result['context']['total_token_usage']['total_tokens'], 3307878)
        self.assertEqual(result['credits']['balance'], '8920.3102425000')
        self.assertEqual([(w['label'], w['percent'], w['resets_at']) for w in result['windows']],
                         [('5h', 12.5, 2000000000), ('168h', 55, 2000100000)])

    def test_rollout_precedes_rounded_screen(self):
        with patch.object(server, 'capture', return_value='  gpt-other low · Context 99% left'):
            result = self.report(self.rollout())
        self.assertEqual(result['model'], 'gpt-6.1-sol')
        self.assertEqual(result['effort'], 'high')
        self.assertAlmostEqual(result['context']['percent'], 128537 / 475000 * 100)

    def test_screen_fallback_without_invented_tokens_or_reset(self):
        with patch.object(server, 'capture', return_value=(self.fixture / 'codex_footer.txt').read_text()):
            result = self.report(server.codex_state())
        self.assertEqual(result['context'], {'percent': 27})
        self.assertEqual(result['effort'], 'high')
        self.assertEqual([w['percent'] for w in result['windows']], [13, 55])
        self.assertTrue(all(w['resets_at'] is None for w in result['windows']))
        self.assertNotIn('credits', result)

    def test_screen_formats_and_missing_effort(self):
        self.assertEqual(footer.codex_screen('  GPT · Context 97% left')['context']['percent'], 3)
        result = footer.codex_screen('\x1b[2m  gpt-5.2-codex xhigh · 87% context left · ~/x\x1b[0m')
        self.assertEqual((result['model'], result['effort'], result['context']['percent']), ('gpt-5.2-codex', 'xhigh', 13))
        self.assertEqual(footer.codex_screen('  gpt-5 low · Context 18.5% used')['context']['percent'], 18.5)
        self.assertNotIn('effort', footer.codex_screen('  GPT · Context 97% left'))
        self.assertEqual(footer.codex_screen('The example uses Context 50% left.\n› '), {})
        self.assertEqual(footer.codex_screen('  87% context left · ? for shortcuts'), {'context': {'percent': 13}, 'windows': []})
        self.assertEqual(footer.codex_screen('  GPT high · ~/x · Credits 0')['credits'], {'balance': '0'})
        self.assertNotIn('context', footer.codex_screen('  GPT high · 5h 87% left'))

    def test_fresh_codex_default_footer_reports_model_and_tier_without_effort(self):
        for width in (60, 120):
            with self.subTest(width=width):
                frame = (self.fixture / 'codex_0.172.0_model' / f'fresh_default_{width}.ansi').read_text()
                result = footer.codex_screen(frame)
                self.assertEqual(result, {'model': 'GPT-6-Luna', 'tier': 'fast',
                                          'context': {'percent': 0}, 'windows': []})
        for effort, accepted in (('default', True), ('defaulted', False), ('default default', False)):
            with self.subTest(effort=effort):
                result = footer.codex_screen(f'  GPT-6.2-Sol {effort} · ~/x · Context 0% used')
                self.assertEqual(result.get('model'), 'GPT-6.2-Sol' if accepted else None)
                self.assertNotIn('effort', result)
        self.assertNotIn('effort', footer.codex({'model': 'GPT-6.2-Sol', 'effort': 'default'}))

    def test_codex_screen_skips_menu_key_rows(self):
        # Codex 0.172.0's effort card at 60 columns: its key row reads like "MODEL EFFORT ·" with the `default` effort.
        fixture = Path(__file__).parent / 'fixtures' / 'codex_0.172.0_model' / 'effort_wrapped_60.ansi'
        self.assertEqual(footer.codex_screen(fixture.read_text()), {})
        for row in ('  enter default · s session · esc back', '  enter low · esc to cancel'):
            with self.subTest(row=row):
                self.assertEqual(footer.codex_screen(row), {})
        self.assertEqual(footer.codex_screen('  GPT-6-Luna default fast · ~/x · Context 0% used')['model'], 'GPT-6-Luna')

    def test_codex_screen_reports_canonical_effort_ids(self):
        for label, effort in (('extra high', 'xhigh'), ('XHIGH', 'xhigh'), ('Max', 'max'), ('ULTRA', 'ultra'),
                              ('minimal', 'minimal'), ('none', 'none')):
            with self.subTest(label=label):
                shown = footer.codex_screen(f'  gpt-6.2-sol {label} · Context 29% used')
                self.assertEqual((shown['model'], shown['effort']), ('gpt-6.2-sol', effort))
                self.assertEqual(footer.codex({'model': shown['model'], 'effort': label})['effort'], effort)

    def test_clear_uses_screen_without_mutating_rollout_context(self):
        state = self.rollout()
        with patch.object(server, 'capture', return_value='OpenAI Codex\n› \n  GPT high · Context 100% left'):
            result = self.report(state)
        self.assertEqual(result['context'], {'percent': 0})
        self.assertEqual(state['usage'][0]['tokens'], 128537)

    def test_rate_only_event_keeps_context_and_handles_weekly_primary(self):
        state = self.rollout()
        server.codex_consume(state, 3, {'type': 'event_msg', 'payload': {'type': 'token_count', 'info': None,
            'rate_limits': {'primary': {'used_percent': 0, 'window_minutes': 10080, 'resets_at': 2000100000},
                            'secondary': None, 'credits': {'balance': '0', 'unlimited': False}}}})
        result = self.report(state)
        self.assertEqual(result['context']['tokens'], 128537)
        self.assertEqual(result['windows'], [{'label': '168h', 'percent': 0, 'resets_at': 2000100000}])
        self.assertEqual(result['credits']['balance'], '0')

    def test_missing_values_stay_hidden(self):
        result = self.report(server.codex_state())
        self.assertEqual(result, {'status': '', 'windows': []})
        state = server.codex_state()
        server.codex_consume(state, 0, {'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {},
            'rate_limits': {'primary': {'used_percent': None, 'window_minutes': 300}, 'credits': {'unlimited': True}}}})
        result = self.report(state)
        self.assertEqual(result['windows'], [])
        self.assertTrue(result['credits']['unlimited'])

    def test_chat_payload_includes_footer_and_unknown_session_falls_back(self):
        path = self.folder / 'rollout.jsonl'
        path.write_text((self.fixture / 'codex_footer.jsonl').read_text())
        config = {'agent': 'codex', 'id': '%fixture', 'thread': 'fixture', 'transcript': str(path), 'writable': True}
        with patch.object(server, 'live_status', return_value={'state': 'Idle', 'approval': None}):
            data = server.chat_payload(config)
        self.assertEqual(data['footer']['credits']['balance'], '8920.3102425000')
        self.assertEqual(data['footer']['context'], data['usage']['context'])
        config['transcript'] = str(self.folder / 'missing')
        # Clear the account cache so this also checks the screen-only case.
        server.RATES_FILE.unlink()
        with patch.object(server, 'capture', return_value='  GPT medium · Context 98% left'):
            result = server.snapshot(config)['footer']
        self.assertEqual((result['model'], result['context']['percent']), ('GPT', 2))


class ModeTests(unittest.TestCase):
    def run_cycle(self, cycle, start, target):
        state = {'at': start, 'presses': 0}
        def press():
            state['presses'] += 1
            state['at'] = (state['at'] + 1) % len(cycle)
        read = lambda: cycle[state['at']]
        return footer.set_mode(read, press, target, sleep=lambda _: None), state['presses']

    def test_reaches_target(self):
        cycle = [{'mode': mode, 'mode_row': mode}
                 for mode in ('⏸ manual mode on', '⏵⏵ accept edits on', '⏸ plan mode on', '⏵⏵ auto mode on')]
        self.assertEqual(self.run_cycle(cycle, 3, 'plan'), ({'mode': 'plan'}, 3))
        self.assertEqual(self.run_cycle(cycle, 0, 'default'), ({'mode': 'default'}, 0))

    def test_missing_mode_stops_after_one_round(self):
        cycle = [{'mode': mode, 'mode_row': mode} for mode in ('⏸ manual mode on', '⏵⏵ accept edits on', '⏸ plan mode on')]
        with self.assertRaisesRegex(RuntimeError, 'not offered'):
            self.run_cycle(cycle, 0, 'auto')

    def test_missing_plan_mode_names_the_plan_command(self):
        # The real cycle of a Claude 2.1.358 session where /plan opens a sidebar (B1558).
        cycle = [{'mode': mode, 'mode_row': mode} for mode in ('⏸ manual mode on', '⏵⏵ accept edits on', '⏵⏵ auto mode on')]
        with self.assertRaisesRegex(RuntimeError, '^Send /plan and your task instead.*no Plan mode to switch to'):
            self.run_cycle(cycle, 0, 'plan')

    def test_claude_337_mode_screens(self):
        for name, mode in (('manual', 'default'), ('accept_edits', 'accept'), ('plan', 'plan'), ('auto', 'auto')):
            for width in (120, 60):
                for ext in ('ansi', 'txt'):
                    file = MODE_SCREENS / f'idle_{name}_{width}col.{ext}'
                    with self.subTest(file=file.name):
                        result = footer.mode_screen(file.read_text())
                        self.assertIs(result['observed'], True)
                        self.assertEqual(footer.mode_key(result['mode']), mode)
                        self.assertTrue(result['mode_row'].startswith(result['mode']))
                        self.assertNotIn('mode_problem', result)

    def test_claude_353_mode_screens_and_cycle(self):
        # B1556: "? for shortcuts", "/plan to plan first" and a part cut to a bare "…" refused every mode switch.
        fixtures = Path(__file__).parent / 'fixtures'
        for version, width in ((v, w) for v in ('2.1.353', '2.1.354', '2.1.355', '2.1.356', '2.1.357', '2.1.358') for w in (120, 47)):
            cycle = [footer.mode_screen((fixtures / f'claude_{version}_modes/{mode}_{width}.ansi').read_text())
                     for mode in ('default', 'accept', 'plan', 'auto')]
            for start, target, presses in ((0, 'auto', 3), (1, 'default', 3), (3, 'default', 1)):
                with self.subTest(version=version, width=width, start=start, target=target):
                    self.assertEqual(self.run_cycle(cycle, start, target), ({'mode': target}, presses))
        hint = footer.mode_screen((fixtures / 'claude_2.1.353_modes/auto_plan_hint_120.ansi').read_text())
        self.assertIn('/plan to plan first', hint['mode_row'])
        press = Mock()
        self.assertEqual(footer.set_mode(lambda: hint, press, 'auto'), {'mode': 'auto'})
        press.assert_not_called()
        # 2.1.357 cuts the hint 3 columns before the pane edge, which refused every mode switch at 49 to 70 columns.
        for width, cut in ((60, '/plan to plan f…'), (70, '/plan to p…')):
            with self.subTest(width=width):
                hint = footer.mode_screen((fixtures / f'claude_2.1.358_modes/auto_plan_hint_{width}.ansi').read_text())
                self.assertTrue(hint.get('mode_row', '').endswith(cut), hint.get('mode_problem'))
        # An effort change shows "◐ medium · /effort" at the right end of the row for some seconds.
        noticed = footer.mode_screen((fixtures / 'claude_2.1.358_modes/auto_effort_notice_120.ansi').read_text())
        self.assertEqual((noticed['mode'], noticed.get('mode_problem')), ('⏵⏵ auto mode on', None))

    def test_manual_mode_label_is_exact_after_parsing(self):
        for suffix in (' · esc to interrupt', ' · ← for agents'):
            with self.subTest(suffix=suffix):
                parsed = footer.parse(screen('❯', below='  ⏸ manual mode on' + suffix))
                self.assertEqual(footer.mode_key(parsed['mode']), 'default')
        for label in ('⏸ manual mode o…', '⏸ manual mode off', 'manual mode on ⏸',
                      '⏸ manualmode on', '⏸ Manual mode on'):
            with self.subTest(label=label):
                self.assertIsNone(footer.mode_key(footer.parse(screen('❯', below='  ' + label))['mode']))

    def test_claude_337_mode_cycle(self):
        cycle = [footer.mode_screen((MODE_SCREENS / f'idle_{name}_120col.ansi').read_text())
                 for name in ('auto', 'manual', 'accept_edits', 'plan')]
        for start, target, presses in ((0, 'default', 1), (1, 'plan', 2), (3, 'default', 2)):
            with self.subTest(start=start, target=target):
                self.assertEqual(self.run_cycle(cycle, start, target), ({'mode': target}, presses))

    def test_set_mode_explains_why_the_footer_cannot_be_used(self):
        cases = (
            (screen('❯', below='  ⏸ foo mode on'), None,
             "Unknown permission mode '⏸ foo mode on'. A newer Claude Code version may have changed it; "
             'Tether checked the modes on 2.1.358. Use the terminal view.'),
            (screen('❯', below='  ⏸ foo mode on'), '2.1.340',
             "Unknown permission mode '⏸ foo mode on'. Claude Code 2.1.340 may have changed it; "
             'Tether checked the modes on 2.1.358. Use the terminal view.'),
            (screen('❯', below='  ⏸ foo mode on'), '2.1.358',
             "Unknown permission mode '⏸ foo mode on'. Tether does not know this label on Claude Code 2.1.358. "
             'Use the terminal view.'),
            ('No input box', '2.1.340', 'Cannot read the permission mode. Claude Code 2.1.340 may have changed it; '
             'Tether checked the modes on 2.1.358. Widen the pane or use the terminal view.'),
            ('No input box', None, 'Cannot read the permission mode. A newer Claude Code version may have changed it; '
             'Tether checked the modes on 2.1.358. Widen the pane or use the terminal view.'),
        )
        for frame, version, message in cases:
            with self.subTest(frame=frame, version=version):
                press = Mock()
                with self.assertRaises(RuntimeError) as raised:
                    footer.set_mode(lambda: footer.mode_screen(frame), press, 'auto', version=version)
                self.assertEqual(str(raised.exception), message)
                press.assert_not_called()

    def test_set_mode_needs_the_row_that_mode_screen_verified(self):
        # parse() alone does not check the whole row, so its result never leads to a key.
        frame = (MODE_SCREENS / 'idle_manual_120col.txt').read_text()
        press = Mock()
        with self.assertRaisesRegex(RuntimeError, '^Cannot read the permission mode'):
            footer.set_mode(lambda: footer.parse(frame), press, 'auto')
        press.assert_not_called()

    def test_set_mode_never_presses_on_a_near_miss_of_a_known_label(self):
        # Review of b9ebaf0c: the cycle hint inside the label, or a known word in an unknown label, must not pass.
        manual = (MODE_SCREENS / 'idle_manual_120col.txt').read_text()
        auto = (MODE_SCREENS / 'idle_auto_120col.txt').read_text()
        frames = (
            manual.replace('⏸ manual mode on', '⏸ manual mode (shift+tab to cycle) on'),
            manual.replace('⏸ manual mode on', '⏸ auto mode off'),
            manual.replace('⏸ manual mode on', '⏸ manual mode on (shift+tab to cycle) on'),
            auto.replace('⏵⏵ auto mode on (shift+tab to cycle)', '⏵⏵ auto mode (shift+tab to cycle) on'),
            auto.replace('⏵⏵ auto mode on', '⏵⏵ auto mode on now'),
            auto.replace('⏵⏵ auto mode on', '⏸ auto mode on'),
        )
        for frame in frames:
            self.assertNotIn(frame, (manual, auto))
            for target in ('default', 'accept', 'plan', 'auto'):
                with self.subTest(frame=frame.splitlines()[-1], target=target):
                    press = Mock()
                    with self.assertRaisesRegex(RuntimeError, '^Unknown permission mode'):
                        footer.set_mode(lambda: footer.mode_screen(frame), press, target, sleep=lambda _: None)
                    press.assert_not_called()

    def test_set_mode_never_presses_without_a_verified_mode_line(self):
        # Review of 119d25c4: no mode line (a notice in its place) and unknown text after the label refuse.
        manual = (MODE_SCREENS / 'idle_manual_60col.txt').read_text()
        frames = (
            manual.replace('⏸ manual mode on', 'Manual mode off'),
            manual.replace('  ⏸ manual mode on', ''),
            manual.replace('⏸ manual mode on', '⏸ manual mode on · confirming selection'),
            manual.replace('⏸ manual mode on', '⏸ manual mode on · esc to interrupt · confirming selection'),
            manual.replace('⏸ manual mode on', '⏸ manual mode on · confirming…'),
            manual.replace('⏸ manual mode on', '⏸ manual mode on · 2 shells · enter to view tasks extra'),
        )
        for frame in frames:
            self.assertNotEqual(frame, manual)
            for target in ('default', 'accept', 'plan', 'auto'):
                with self.subTest(frame=frame.splitlines()[-1], target=target):
                    press = Mock()
                    with self.assertRaises(RuntimeError):
                        footer.set_mode(lambda: footer.mode_screen(frame), press, target, sleep=lambda _: None,
                                        version='2.1.337')
                    press.assert_not_called()
        frame = manual.replace('⏸ manual mode on', '⏸ manual mode on · confirming selection')
        with self.assertRaisesRegex(RuntimeError, "^Unknown text after the permission mode: 'confirming selection'"):
            footer.set_mode(lambda: footer.mode_screen(frame), Mock(), 'auto', version='2.1.337')

    def test_set_mode_checks_the_mode_row_as_shown(self):
        # Review of f7537359: a hint inside a later part, a cut part away from the pane edge, the bypass label,
        # and a draft that quotes mode rows.
        manual = (MODE_SCREENS / 'idle_manual_120col.txt').read_text()
        refused = (
            (manual.replace('⏸ manual mode on', '⏸ manual mode on · esc (shift+tab to cycle) to interrupt'),
             "^Unknown text after the permission mode: 'esc \\(shift\\+tab to cycle\\) to interrupt'"),
            (manual.replace('⏸ manual mode on', '⏸ manual mode on · e…'),
             "^Unknown text after the permission mode: 'e…'"),
            (manual.replace('⏸ manual mode on', '⏵⏵ bypass permissions on (shift+tab to cycle)'),
             "^Unknown permission mode '⏵⏵ bypass permissions on'"),
            (manual.replace('⏸ manual mode on', '⏸ manual mode on (shift+tab to cycle) · esc to interrupt x'),
             "^Unknown text after the permission mode: 'esc to interrupt x'"),
        )
        for frame, message in refused:
            self.assertNotEqual(frame, manual)
            for target in ('default', 'accept', 'plan', 'auto'):
                with self.subTest(frame=frame.splitlines()[-1], target=target):
                    press = Mock()
                    with self.assertRaisesRegex(RuntimeError, message):
                        footer.set_mode(lambda: footer.mode_screen(frame), press, target, sleep=lambda _: None,
                                        version='2.1.337')
                    press.assert_not_called()
        # Hook state still names bypass; only the switch refuses it.
        self.assertEqual(footer.mode_key('⏵⏵ bypass permissions on'), 'bypass')
        draft = manual.replace('\n❯\xa0\n', '\n❯\xa0⏵⏵ accept edits on (shift+tab to cycle) · esc to interrupt\n  ⏸ plan mode on\n')
        self.assertNotEqual(draft, manual)
        result = footer.mode_screen(draft)
        self.assertEqual((result['mode'], result['mode_row'], result.get('mode_problem')),
                         ('⏸ manual mode on', '⏸ manual mode on', None))
        press = Mock()
        self.assertEqual(footer.set_mode(lambda: footer.mode_screen(draft), press, 'default'), {'mode': 'default'})
        press.assert_not_called()

    def test_set_mode_checks_the_borders_and_targets(self):
        # Review of e1dede8f: a draft row that starts with '─', an unknown row with a skipped notice's words, a bypass
        # target from a verified screen, and a changed mode row must not press keys; the refusal names the version.
        manual = (MODE_SCREENS / 'idle_manual_120col.txt').read_text()
        rule = '─' * 120
        refused = (
            (manual.replace('\n❯\xa0\n', '\n❯\xa0draft\n─── not a border\n'),
             '^Tether cannot verify the Claude input box. Claude Code 2.1.340 may have changed it'),
            (manual.replace('\n❯\xa0\n', '\n❯\xa0draft\n' + rule + '\n'),
             '^Tether cannot verify the Claude input box.'),
            (manual.replace(rule + '\n  Haiku', '─' * 100 + '\n  Haiku'),
             '^Tether cannot verify the Claude input box.'),
            (manual.replace('  ⏸ manual mode on', '  ⏸ manual mode on\n  Pasted text · paste again to expand'),
             "^Unknown row under the permission mode: 'Pasted text · paste again to expand'"),
            # Review of a10bf32d: a top border that is text starting with '─', and a menu hint under the box.
            (manual.replace(rule + '\n❯', '─' * 10 + 'x' * 110 + '\n❯'),
             '^Tether cannot verify the Claude input box. Claude Code 2.1.340 may have changed it'),
            (manual.replace('  ⏸ manual mode on', '  Enter to select · Esc to cancel\n  ⏸ manual mode on'),
             '^Tether cannot verify the Claude input box.'),
            # Review of 3a4cf20d: an unindented row inside the box, alone or after a wrapped draft row.
            (manual.replace('\n❯\xa0\n', '\n❯\xa0draft\nunindented row\n'),
             '^Tether cannot verify the Claude input box.'),
            (manual.replace('\n❯\xa0\n', '\n❯\xa0a draft that wraps\n  onto a second row\nunindented row\n'),
             '^Tether cannot verify the Claude input box.'),
            # A draft row that quotes the bottom border (draft rows are indented).
            (manual.replace('\n❯\xa0\n', '\n❯\xa0draft\n  ' + '─' * 118 + '\n'),
             '^Tether cannot verify the Claude input box.'),
            (manual.replace('⏸ manual mode on', 'Manual permissions active'),
             '^Cannot read the permission mode. Claude Code 2.1.340 may have changed it; Tether checked the modes on '
             '2.1.358.'),
        )
        for frame, message in refused:
            self.assertNotEqual(frame, manual)
            for target in ('default', 'accept', 'plan', 'auto'):
                with self.subTest(frame=frame.splitlines()[-3:], target=target):
                    press = Mock()
                    with self.assertRaisesRegex(RuntimeError, message):
                        footer.set_mode(lambda: footer.mode_screen(frame), press, target, sleep=lambda _: None,
                                        version='2.1.340')
                    press.assert_not_called()
        # A wrapped draft (indented rows) is accepted; the footer under the box decides.
        wrapped = manual.replace('\n❯\xa0\n', '\n❯\xa0a draft that wraps\n  onto a second row\n\n  and a third\n')
        self.assertNotEqual(wrapped, manual)
        press = Mock()
        self.assertEqual(footer.set_mode(lambda: footer.mode_screen(wrapped), press, 'default'), {'mode': 'default'})
        press.assert_not_called()
        # The input row itself may quote a border: it is the draft, and the footer under the box still decides.
        quoted = manual.replace('\n❯\xa0\n', '\n❯\xa0' + '─' * 50 + '\n')
        self.assertNotEqual(quoted, manual)
        press = Mock()
        self.assertEqual(footer.set_mode(lambda: footer.mode_screen(quoted), press, 'default'), {'mode': 'default'})
        press.assert_not_called()
        for target in ('bypass', 'dontAsk', ''):
            with self.subTest(target=target):
                press = Mock()
                with self.assertRaisesRegex(ValueError, '^Unknown mode.'):
                    footer.set_mode(lambda: footer.mode_screen(manual), press, target)
                press.assert_not_called()

    def test_mode_switch_refuses_the_modes_only_stop_reads(self):
        # B1698: Stop needs the verified row in bypass permissions and don't ask mode. The switch still presses no key.
        folder = MODE_SCREENS.with_name('claude_2.1.358_reply_text')
        for name, label in (('bypass_text_120', '⏵⏵ bypass permissions on'), ('bypass_ended_60', '⏵⏵ bypass permissions on'),
                            ('dontask_text_120', "⏵⏵ don't ask on"), ('dontask_quote_120', "⏵⏵ don't ask on")):
            result = footer.mode_screen((folder / f'{name}.ansi').read_text())
            self.assertTrue(result['mode_row'].startswith(label))
            for target in ('default', 'accept', 'plan', 'auto'):
                with self.subTest(name=name, target=target):
                    press = Mock()
                    with self.assertRaisesRegex(RuntimeError, f"^Unknown permission mode .{label}"):
                        footer.set_mode(lambda: result, press, target, sleep=lambda _: None)
                    press.assert_not_called()

    def test_unindented_row_in_the_box_never_presses(self):
        # Review of 3a4cf20d, at both captured widths: the box holds only draft rows (empty or indented two spaces).
        for width in (60, 120):
            manual = (MODE_SCREENS / f'idle_manual_{width}col.txt').read_text()
            for inside in ('unindented row', 'a draft\n  wrapped row\nunindented row', ' one space'):
                frame = manual.replace('\n❯\xa0\n', '\n❯\xa0draft\n' + inside + '\n')
                self.assertNotEqual(frame, manual)
                for target in ('default', 'accept', 'plan', 'auto'):
                    with self.subTest(width=width, inside=inside, target=target):
                        press = Mock()
                        with self.assertRaisesRegex(RuntimeError, '^Tether cannot verify the Claude input box.'):
                            footer.set_mode(lambda: footer.mode_screen(frame), press, target, sleep=lambda _: None)
                        press.assert_not_called()

    def test_set_mode_accepts_every_captured_suffix(self):
        # The forms seen after a mode label in server/fixtures (counts with real numbers).
        manual = (MODE_SCREENS / 'idle_manual_120col.txt').read_text()
        for suffix in ('esc to interrupt', '← for agents', '1 shell', '2 shells, 1 monitor', '1 shell, 2 monitors',
                       '↓ to manage', '↓ to resume subagent', 'enter to view tasks', '3 local agents',
                       '1 shell · 1 monitor', 'esc to interrupt · ← for agents'):
            frame = manual.replace('⏸ manual mode on', '⏸ manual mode on · ' + suffix)
            with self.subTest(suffix=suffix):
                press = Mock()
                self.assertEqual(footer.set_mode(lambda: footer.mode_screen(frame), press, 'default'),
                                 {'mode': 'default'})
                press.assert_not_called()

    def test_cut_last_part_only_at_the_pane_edge(self):
        manual = (MODE_SCREENS / 'idle_manual_60col.txt').read_text()
        for cut in ('← for …', '↓ to r…', 'enter to view tas…', 'esc to interrupt …', '1 shell, 1 mon…',
                    'esc to interrupt · ← for …', '…', '? for shortcuts · …'):
            row = '  ⏸ manual mode on · ' + cut
            width = footer.terminal_columns(row)
            for pane, accepted in ((width, True), (width + 1, True), (width + 3, True), (width + 4, False),
                                   (width + 20, False)):
                frame = manual.replace('  ⏸ manual mode on', row).replace('─' * 60, '─' * pane)
                with self.subTest(cut=cut, pane=pane):
                    press = Mock()
                    if accepted:
                        self.assertEqual(footer.set_mode(lambda: footer.mode_screen(frame), press, 'default'),
                                         {'mode': 'default'})
                    else:
                        with self.assertRaisesRegex(RuntimeError, '^Unknown text after the permission mode'):
                            footer.set_mode(lambda: footer.mode_screen(frame), press, 'default')
                    press.assert_not_called()
        for part in (' …', 'x…', '1 shell extra…', 'e x…', '⧉ 3 lines selected', 'esc to'):
            with self.subTest(part=part):
                self.assertFalse(footer.known_mode_suffix(part, True))
        for part in ('← for …', '…'):
            self.assertFalse(footer.known_mode_suffix(part, False))

    def test_background_tasks_label_whole_and_cut(self):
        folder = Path(__file__).parent / 'fixtures' / 'claude_2.1.358_background_tasks'
        captures = sorted(folder.glob('*.ansi'))
        self.assertEqual(len(captures), 14)
        for file in captures:
            with self.subTest(capture=file.stem):
                press = Mock()
                self.assertEqual(footer.set_mode(lambda: footer.mode_screen(file.read_text()), press, 'default'),
                                 {'mode': 'default'})
                press.assert_not_called()
        # Claude cuts the label with no "…" only when the whole label does not fit the pane.
        manual = (MODE_SCREENS / 'idle_manual_60col.txt').read_text()
        for part in ('2', '2 back', '2 background', '2 background task'):
            row = '  ⏸ manual mode on · ' + part
            full = footer.terminal_columns('  ⏸ manual mode on · 2 background tasks')
            for pane, accepted in ((full + 1, True), (full + 2, False), (full + 20, False)):
                frame = manual.replace('  ⏸ manual mode on', row).replace('─' * 60, '─' * pane)
                with self.subTest(part=part, pane=pane):
                    self.assertEqual('mode_row' in footer.mode_screen(frame), accepted)
        for row, pane in (('  ⏸ manual mode on · 2 backgrounds', 44), ('  ⏸ manual mode on · 2 ·', 26),
                          ('  ⏸ manual mode on · 1 shell ·', 60), ('  ⏸ manual mode on · 1 background task', 60),
                          ('  ⏸ manual mode on · 1', 32), ('  ⏸ manual mode on · 0', 28),  # "1 monitor" fits 32 columns
                          ('  ⏸ manual mode on · 2 background', 30)):  # wider than the pane
            frame = manual.replace('  ⏸ manual mode on', row).replace('─' * 60, '─' * pane)
            with self.subTest(row=row, pane=pane):
                self.assertNotIn('mode_row', footer.mode_screen(frame))

    def test_known_notices_do_not_block_the_mode_switch(self):
        """B1701: real rows under the mode row that take no key, and counts that Claude cuts with no "…"."""
        folder = Path(__file__).parent / 'fixtures' / 'claude_2.1.358_mode_notices'
        captures = sorted(folder.glob('*.ansi'))
        self.assertEqual(len(captures), 10)
        for file in captures:
            text = file.read_text()
            with self.subTest(capture=file.stem):
                press = Mock()
                if file.stem.startswith('shell_'):  # shell mode shows no permission mode
                    with self.assertRaisesRegex(RuntimeError, '^Cannot read the permission mode'):
                        footer.set_mode(lambda: footer.mode_screen(text), press, 'accept')
                else:
                    self.assertEqual(footer.set_mode(lambda: footer.mode_screen(text), press, 'default'),
                                     {'mode': 'default'})
                press.assert_not_called()
        manual = (MODE_SCREENS / 'idle_manual_60col.txt').read_text().rstrip('\n')
        for row in ('  tmux focus-events off ·…', "  You've used 82% of your weekly limit ·…", "  You've used 82% of your…"):
            with self.subTest(row=row):
                self.assertNotIn('mode_problem', footer.mode_screen(manual + '\n' + row))
        for row in ("  You've used 82% of your files", "  You've used all of your weekly limit", '  tmux focus-events on',
                    "  Tip: You've used 82% of your weekly limit", '  ◐ medium', '  ctrl+y to paste deleted text now'):
            with self.subTest(row=row):
                self.assertRegex(footer.mode_screen(manual + '\n' + row)['mode_problem'], '^Unknown row under')

    def test_agent_count_row_does_not_block_the_mode_switch(self):
        """B1727: with more than 5 agents, Claude counts the rest in a row under them."""
        folder = Path(__file__).parent / 'fixtures' / 'claude_2.1.358_more_agents'
        for name, mode in (('idle_manual_120', 'default'), ('idle_accept_120', 'accept'), ('idle_plan_60', 'plan')):
            text = (folder / f'{name}.ansi').read_text()
            with self.subTest(capture=name):
                press = Mock()
                self.assertEqual(footer.set_mode(lambda: footer.mode_screen(text), press, mode), {'mode': mode})
                press.assert_not_called()
                parsed = footer.parse(text)
                self.assertEqual(len(parsed['agents']), 6)
                self.assertNotIn('↓ 2 more', [parsed['status'], *parsed['notices']])
        for name in ('focus_main_120', 'focus_scrolled_120', 'focus_scrolled_60'):  # the agent list has the keys
            text = (folder / f'{name}.ansi').read_text()
            with self.subTest(capture=name):
                press = Mock()
                with self.assertRaisesRegex(RuntimeError, '^Cannot read the permission mode'):
                    footer.set_mode(lambda: footer.mode_screen(text), press, 'accept')
                press.assert_not_called()
        manual = (MODE_SCREENS / 'idle_manual_60col.txt').read_text().rstrip('\n')
        agents = '\n  ● main\n  ◯ general-purpose  Probe agent 1    15s · ↓ 30.8k tokens'
        self.assertNotIn('mode_problem', footer.mode_screen(manual + agents + '\n  ↓ 2 more'))
        for under in ('\n  ↓ 2 more', agents + '\n  ↓ 2 more\n  ↓ 2 more', '\n  ↓ 2 more' + agents,
                      agents + '\n ↓ 2 more', agents + '\n  ↓ 0 more', agents + '\n  ↓ 2 more files'):
            with self.subTest(under=under):
                self.assertRegex(footer.mode_screen(manual + under)['mode_problem'], '^Unknown row under')

    def test_counts_cut_without_ellipsis(self):
        manual = (MODE_SCREENS / 'idle_manual_60col.txt').read_text()
        for part, room, accepted in (
                ('1 shell, 1 monito', 2, True), ('1 shell, 1', 6, True), ('1 shell,', 4, True), ('1', 5, True),
                ('1 shell, 1 monito', 3, False), ('1 shell, 1', 20, False), ('1 shell,', 10, False),  # the rest fits
                ('1 shell, 1 mango', 0, False), ('1 shel, 1', 2, False), (', 1', 2, False), ('1 shell, 0', 2, False),
                ('1 shell, 1 background', 0, False), ('1 shell, 2', 11, False), ('1 shell, 2 back', 2, False), ('1 background task', 0, False), ('1,', 0, False)):
            row = '  ⏸ manual mode on · ' + part
            frame = manual.replace('  ⏸ manual mode on', row).replace('─' * 60, '─' * (footer.terminal_columns(row) + room))
            with self.subTest(part=part, room=room):
                self.assertEqual('mode_row' in footer.mode_screen(frame), accepted)

    def test_mode_switch_refuses_in_an_agent_view(self):
        """B1704, B1707: the label is known now, so only the view itself can refuse these."""
        folder = Path(__file__).parent / 'fixtures' / 'claude_2.1.358_stop_focus'
        for name in ('view_pill_120', 'view_pill_48', 'view_pill_box_120', 'view_pill_box_48', 'view_box_48'):
            with self.subTest(name=name):
                frame = (folder / (name + '.ansi')).read_text()
                self.assertEqual(footer.mode_screen(frame)['mode_problem'], footer.AGENT_VIEW)
                press = Mock()
                with self.assertRaisesRegex(RuntimeError, '^' + re.escape(footer.AGENT_VIEW) + '$'):
                    footer.set_mode(lambda: footer.mode_screen(frame), press, 'plan', version='2.1.358')
                press.assert_not_called()

    def test_mode_screen_reads_the_row_beside_a_stashed_draft(self):
        """B1731: each shape of the "draft stashed" label."""
        folder = Path(__file__).parent / 'fixtures' / 'claude_2.1.358_stash'
        files = sorted(folder.glob('*.ansi'))
        self.assertGreaterEqual(len(files), 8)
        for file in files:
            with self.subTest(file=file.name):
                result = footer.mode_screen(file.read_text())
                self.assertNotIn('mode_problem', result)
                self.assertIn(footer.mode_key(result['mode']), ('default', 'accept'))
                self.assertFalse(any('draft ' in notice for notice in result['notices']))

    def test_mode_screen_reads_a_cut_or_close_notice_before_the_draft_label(self):
        """B1731 r1: rows that the reviewer read on Claude 2.1.358, put into a real capture of each width."""
        folder = Path(__file__).parent / 'fixtures' / 'claude_2.1.358_stash'
        row = '  ⏸ manual mode on · ? for shortcuts · ← for agents'
        wide = (folder / 'effort-row-120.ansi').read_text()
        narrow = (folder / 'effort-own-row-50.ansi').read_text()
        frames = []
        for notice in ('◐ medium · /effort', '● high · /effort', '○ low · /effort'):
            for gap in (' ', '  '):
                lines = wide.rstrip('\n').split('\n')
                shown = f'{row}{gap}{notice} · draft stashed'
                lines[-1] = shown
                frames.append((notice + gap + '|', '\n'.join(lines)))
        for cut in ('◐ medium · /effo…', '◐ medium · /ef…', '◐ medium …', '◐ med…', '◐…', '○…', '● high · /effo…', 'tmu…',
                    'ctrl+g to edit in Vi…', '…'):
            lines = narrow.rstrip('\n').split('\n')
            lines[-1] = f'    {cut} · draft stashed'
            frames.append((cut, '\n'.join(lines)))
        for name, frame in frames:
            with self.subTest(name=name):
                result = footer.mode_screen(frame)
                self.assertNotIn('mode_problem', result)
                self.assertEqual(footer.mode_key(result['mode']), 'default')
                self.assertIn('mode_row', result)
        for other in ('  tmux focus-events on… · draft stashed', '  tmux something else… · draft stashed',
                      '  anything… · draft stashed', '  Esc… · draft stashed', '  ctrl+g_bad… · draft stashed',
                      '  ⏸ manual mode on · unknown… · draft stashed'):
            with self.subTest(other=other):  # only the label may go: the unknown text stays, and is refused
                self.assertIn('…', terminal_input.CLAUDE_FOOTER_NOTICE.sub('', other))

    def test_mode_screen_accepts_every_captured_footer(self):
        fixtures = Path(__file__).parent / 'fixtures'
        checked = 0
        for file in sorted(fixtures.rglob('*')):
            if file.suffix not in ('.ansi', '.txt') or not file.parent.name.startswith('claude'):
                continue
            if file.parent.name == 'claude_2.1.358_stash_refused':  # B1771: under 20 columns the footer wraps
                continue
            text = file.read_text(errors='replace')
            result = footer.mode_screen(text)
            if result['observed'] and result['mode']:
                plain = [terminal_input.ANSI_SGR.sub('', line).rstrip() for line in text.splitlines()]
                box = terminal_input.claude_input_box_bottom(plain, footer.input_anchor(plain), draft_layout=True) is not None
                checked += box
                # The mode switch trusts the shared input box check: a box it refuses (such as 2.1.325's usage limit
                # countdown with 'Esc to cancel' under the box) is refused here too.
                with self.subTest(file=file.relative_to(fixtures)):
                    if choice_state.claude_question_open(text):  # the box shows, but the dialog has the keys (B1407)
                        self.assertEqual(result.get('mode_problem'), footer.QUESTION_OPEN)
                    elif terminal_input.claude_footer_focus(text) == 'agent view':
                        self.assertIn('mode_problem', result)  # the keys go to a background agent's own chat (B1704)
                    else:
                        self.assertEqual('mode_problem' in result, not box)
        self.assertGreaterEqual(checked, 60)

    def test_mode_screen_rows_around_the_mode_row(self):
        manual = (MODE_SCREENS / 'idle_manual_120col.txt').read_text().rstrip('\n')
        status = '  Haiku 5.5 | ctx 14% (54k/1000k) | 7d 21% | probe-repo | master'
        refused = (
            (manual.replace('  ⏸ manual mode on', '  ⏸ foo mode on\n  ⏸ manual mode on'),
             'The footer shows more than one permission mode row.'),
            (manual.replace('  ⏸ manual mode on', '  ⏸ manual mode on\n  ⏵⏵ auto mode on'),
             'The footer shows more than one permission mode row.'),
            (manual + '\n  Manual mode off', "Unknown row under the permission mode: 'Manual mode off'."),
            (manual + '\n  something new', "Unknown row under the permission mode: 'something new'."),
        )
        for frame, problem in refused:
            self.assertNotEqual(frame, manual)
            with self.subTest(frame=frame.splitlines()[-2:]):
                self.assertEqual(footer.mode_screen(frame)['mode_problem'], problem)
                press = Mock()
                with self.assertRaisesRegex(RuntimeError, '^' + re.escape(problem)):
                    footer.set_mode(lambda: footer.mode_screen(frame), press, 'auto', version='2.1.337')
                press.assert_not_called()
        accepted = (
            manual.replace(status, status + '\n  second status row\n  third status row'),
            manual.replace(status + '\n', ''),
            manual.replace('  ⏸ manual mode on', '  ⏸ manual mode on · 1 monitor\n  ● main\n  ◯ helper  Check build  2m'),
        )
        for frame in accepted:
            self.assertNotEqual(frame, manual)
            with self.subTest(frame=frame.splitlines()[-3:]):
                self.assertNotIn('mode_problem', footer.mode_screen(frame))
                press = Mock()
                self.assertEqual(footer.set_mode(lambda: footer.mode_screen(frame), press, 'default'),
                                 {'mode': 'default'})
                press.assert_not_called()

    def test_hint_is_still_dropped_from_tasks(self):
        parsed = footer.parse(screen('❯', below='  ⏵⏵ auto mode on (shift+tab to cycle) · 2 shells'))
        self.assertEqual((parsed['mode'], parsed['tasks']), ('⏵⏵ auto mode on', ['2 shells']))


class PermissionDialogTests(unittest.TestCase):
    def test_a_permission_dialog_is_not_read_as_the_footer(self):
        # Rebuilt from a phone screenshot (pane %2): the dialog replaces the input box and indents its cursor row,
        # so the newest ❯ line was a sent message in the history. Its title became the model pill and every row a notice.
        rule, dash = '\u2500' * 60, '\u254c' * 60
        screen = ('\u276f Step 2 of 2 first: add the line to ~/.zshenv\n\n\u25cf Reading the file.\n\n' + rule + '\n Read file\n\n'
                  '  Read(\x1b]8;id=n13p79;file:///home/alex/.zshenv\x1b\\/home/alex/.zshenv\x1b]8;;\x1b\\)\n' + dash + '\n'
                  ' Do you want to proceed?\n \u276f 1. Yes\n   2. Yes, allow reading from /home/alex during this session\n   3. No\n\n'
                  ' Esc to cancel \u00b7 Tab to amend\n' + rule + '\n')
        result = footer.parse(screen)
        self.assertEqual((result['status'], result['notices'], result['mode'], result['suggestion']), ('', [], '', ''))

    def test_the_permission_card_shows_only_the_request(self):
        import terminal_input
        rule, dash = '\u2500' * 60, '\u254c' * 60
        screen = ('\u276f Step 2 of 2 first\n\n\u25cf Reading the file.\n\n' + rule + '\n Read file\n\n  Read(/home/alex/.zshenv)\n' + dash + '\n'
                  ' Do you want to proceed?\n \u276f 1. Yes\n   2. Yes, allow reading from /home/alex during this session\n   3. No\n\n'
                  ' Esc to cancel \u00b7 Tab to amend\n' + rule + '\n')
        card = terminal_input.approval(screen)
        self.assertEqual(card['text'], 'Read file\n\n  Read(/home/alex/.zshenv)')
        self.assertEqual([option['id'] for option in card['options']], [1, 2, 3])

    def test_the_input_box_below_a_numbered_history_line_still_parses(self):
        rule = '\u2500' * 40
        screen = ('\u276f 1. Do what is compliant\n   2. okay\n\n\u25cf Done.\n' + rule + '\n\u276f \n' + rule +
                  '\n  Opus 5.5 | ctx 9%\n  \u23f5\u23f5 auto mode on (shift+tab to cycle)\n')
        result = footer.parse(screen)
        self.assertEqual((result['status'], result['mode'], result['notices']), ('Opus 5.5 | ctx 9%', '\u23f5\u23f5 auto mode on', []))

    def test_styled_capture_drops_terminal_links(self):
        import terminal_input
        styled = 'Read(\x1b]8;id=n1;file:///home/alex/.zshenv\x1b\\.zshenv\x1b]8;;\x1b\\) \x1b[1mbold\x1b[0m'
        run = lambda argv, **kwargs: __import__('types').SimpleNamespace(stdout=styled)
        self.assertEqual(terminal_input.capture({'id': '%1'}, run, styled=True), 'Read(.zshenv) \x1b[1mbold\x1b[0m')
        self.assertEqual(terminal_input.capture({'id': '%1'}, run), styled)


if __name__ == '__main__':
    unittest.main()

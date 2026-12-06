import unittest_isolated  # noqa: F401

import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import codex_command_center as center
import needs
from own_time import own_time
import paths
import prompt_actions
import server
import terminal_input

FIXTURES = Path(__file__).with_name('fixtures') / 'codex_0.172.0_command_center'
ENTRY = {'id': '%832', 'agent': 'codex', 'agent_version': '0.172.0', 'thread': 'thread', 'writable': True,
         'owner_pid': 1, 'process_start': 1}
REPLY = {'section': '/tmp/agent-00000/s/000000000000/scratchpad/b832-codex/', 'name': 'Reply ready', 'occurrence': 0}
ASSESS = {'section': '~/apps/tether', 'name': 'Assess agent decision evidence', 'occurrence': 0}
DIVIDER = '\x1b[2m│\x1b[0m'



def frame(stem):
    return (FIXTURES / (stem + '.ansi')).read_text(encoding='utf-8')


def complete_frame(stem):
    return frame(stem).replace('Show more', ' ' * len('Show more'))


class ParseTests(unittest.TestCase):
    def test_loading_more_row(self):
        # Codex 0.172.0 shows "Loading more…" in place of Show more while the next page loads (captured live).
        loading = center.parse(frame('loading_more_120'))
        self.assertEqual(loading['show_more'], {'selected': True, 'loading': True})
        self.assertEqual([(group['count'], group['total']) for group in loading['sections']], [(1, 5)])

    def test_every_capture(self):
        # stem: (group, selected filter, rows per section, task cursor, Show more selected, details, back, scroll)
        cases = {
            'all_100': ('Project', 'All', [17, 1, 2, 1], None, True, None, True, False),
            'all_120': ('Project', 'All', [9, 1], 'Reply ready', False, 'Reply ready', True, False),
            'all_70': ('Project', 'All', [17, 1, 1, 1], None, True, None, True, False),
            'all_80': ('Project', 'All', [17, 1, 2, 1], None, True, None, True, False),
            'details_paragraphs_120': ('Project', 'All', [17, 1, 2, 1], 'Run sleep command', False, 'Run sleep command', True, False),
            'section_paged_120': ('Project', 'Inactive', [17, 1, 1, 1], None, True, None, True, False),
            'cursor_show_more_120': ('Project', 'All', [9, 1], None, True, None, True, False),
            'cursor_up1_120': ('Project', 'All', [9, 1], 'Reply ready', False, 'Reply ready', True, False),
            'cursor_up2_120': ('Project', 'All', [9, 1], ASSESS['name'], False, ASSESS['name'], True, False),
            'filter_inactive_120': ('Project', 'Inactive', [9], None, True, None, True, False),
            'filter_needs_you_120': ('Project', 'Needs you', [], None, True, None, True, False),
            'filter_working_120': ('Project', 'Working', [], None, True, None, True, False),
            'group_directory_scrolled_120': ('Directory', 'All', [1, 2, 1, 2, 1, 1, 1, 1, 2, 1],
                                             None, True, None, True, True),
            'group_model_120': ('Model', 'All', [2, 19], None, True, None, True, False),
            'group_status_120': ('Status', 'All', [1, 20], None, True, None, True, False),
            'no_thread_120': ('Project', 'All', [7, 2, 1], 'Read and implement the spec in /srv/work/apps…',
                              False, 'Read and implement the spec in /srv/w…', False, False),
            'reference_no_thread_120': ('Project', 'All', [10], 'Build B774 auto-grant cap',
                                        False, 'Build B774 auto-grant cap', False, False),
            'show_more_loaded_120': ('Project', 'All', [17, 1, 1, 1], None, True, None, True, False),
            'working_120': ('Project', 'All', [17, 1, 2, 1], None, True, None, True, False),
        }
        special = {'help_120', 'thread_locked_120', 'narrow_60', 'narrow_44', 'chat_after_new_120',
                   'scrolled_headless_120', 'more_below_120', 'scroll_edge_120', 'scroll_after_up_120',
                   'loading_more_120', 'thread_locked_60', 'thread_locked_44', 'thread_locked_30'}
        self.assertEqual(set(cases) | special, {path.stem for path in FIXTURES.glob('*.ansi')})
        for name, (group, filter_name, sizes, cursor, more, detail, back, above) in cases.items():
            with self.subTest(name=name):
                parsed = center.parse(frame(name))
                self.assertEqual(parsed['state'], 'list')
                self.assertEqual(parsed['group'], group)
                self.assertEqual([chip['name'] for chip in parsed['filters']], list(center.FILTER_NAMES))
                self.assertEqual([chip['name'] for chip in parsed['filters'] if chip['selected']], [filter_name])
                counts = [int(count) for count in re.findall(r' (\d+)(?= {2,}|$)',
                                                            (FIXTURES / (name + '.txt')).read_text().splitlines()[1])]
                self.assertEqual([chip['count'] for chip in parsed['filters']], counts)
                self.assertEqual([len(s['rows']) for s in parsed['sections']], sizes)
                self.assertEqual([s['count'] for s in parsed['sections']], sizes)
                rows = [r for s in parsed['sections'] for r in s['rows']]
                self.assertEqual([r['name'] for r in rows if r['selected']], [cursor] if cursor else [])
                self.assertEqual(parsed['show_more'], {'selected': more, 'loading': False})
                self.assertEqual(parsed['details']['title'] if parsed['details'] else None, detail)
                self.assertEqual(parsed['back'], back)
                self.assertEqual(parsed['more_above'], above)
                self.assertFalse(parsed['more_below'])
                self.assertIsNone(parsed['message'])

        help_screen = center.parse(frame('help_120'))
        self.assertEqual(help_screen['state'], 'help')
        self.assertEqual(help_screen['group'], 'Project')
        self.assertEqual(help_screen['filters'], center.parse(frame('all_120'))['filters'])
        self.assertTrue(help_screen['back'])
        locked = center.parse(frame('thread_locked_120'))
        self.assertEqual(locked['state'], 'locked')
        self.assertEqual(locked['message'], 'This conversation is open in another app.')
        self.assertFalse(locked['back'])
        for parsed in (help_screen, locked):
            self.assertEqual(parsed['sections'], [])
            self.assertIsNone(parsed['show_more'])
            self.assertIsNone(parsed['details'])
        self.assertIsNone(locked['group'])
        self.assertEqual(locked['filters'], [])
        for name in ('narrow_60', 'narrow_44', 'chat_after_new_120'):
            with self.subTest(name=name):
                self.assertIsNone(center.parse(frame(name)))

    def test_clipped_frame_opt_in_checks_all_visible_rows(self):
        for name in ('narrow_44', 'narrow_60'):
            with self.subTest(name=name):
                styled = frame(name)
                parsed = center.parse(styled, allow_clipped=True)
                self.assertEqual(parsed['state'], 'list')
                self.assertEqual([item['name'] for item in parsed['filters'] if item['selected']], ['All'])
                self.assertIsNone(center.parse(styled.replace('Tasks', 'Jobs', 1), allow_clipped=True))
                self.assertIsNone(center.parse(styled.replace(' open', ' close'), allow_clipped=True))
                self.assertIsNone(center.parse(styled.replace('Working 0', 'Paused 0'), allow_clipped=True))

    def test_columns_duplicates_and_fields(self):
        title = 'Build  Ready  task'
        with_status_in_title = frame('all_120').replace('Build iPad tab row', title, 1)
        row = center.parse(with_status_in_title)['sections'][0]['rows'][1]
        self.assertEqual((row['name'], row['status']), (title, 'Inactive'))
        # A blank row inside Last message (live, 0.172.0) starts a paragraph; "Needs you: no" is text, not a field.
        blocks = {block['label']: block['text'] for block in center.parse(frame('details_paragraphs_120'))['details']['blocks']}
        self.assertEqual(blocks['Last message'], 'done\n\nNeeds you: no')
        # A filtered list (live, 0.172.0): the group row says "1 of 2" when 1 of its 2 tasks matches the filter.
        paged = center.parse(frame('section_paged_120'))
        self.assertEqual([(section['count'], section['total']) for section in paged['sections']], [(17, 17), (1, 1), (1, 2), (1, 1)])
        narrow = center.parse(frame('all_100'))
        self.assertTrue(all(row['status'] is None and row['updated'] is None
                            for section in narrow['sections'] for row in section['rows']))
        working = center.parse(frame('working_120'))
        rows = working['sections'][0]['rows']
        twins = [row for row in rows if row['name'] == 'Read and implement the spec in /srv/work/apps…']
        self.assertEqual([r['occurrence'] for r in twins], [0, 1])
        self.assertEqual([r['mark'] for r in twins], ['○', '●'])
        self.assertTrue(all(r['truncated'] for r in twins))
        running = [r for s in working['sections'] for r in s['rows'] if r['status'] == 'Working']
        self.assertEqual([(r['name'], r['updated']) for r in running], [('Run sleep command', '3s ago')])

        details = center.parse(frame('all_120'))['details']
        self.assertEqual(details['status'], 'Ready')
        self.assertEqual(details['fields'], [
            {'label': 'Model', 'value': 'gpt-6.2-sol'}, {'label': 'Reasoning', 'value': 'max'},
            {'label': 'Tokens', 'value': '30.6K in · 110 out'},
        ])
        self.assertEqual(details['blocks'], [
            {'label': 'Project', 'text': REPLY['section'].rstrip('/')},
            {'label': 'Last message', 'text': 'ready'},
            {'label': 'Prompt', 'text': 'Reply with the single word ready and do nothing else.'},
        ])
        blocks = center.parse(frame('reference_no_thread_120'))['details']['blocks']
        self.assertEqual(blocks[:2], [
            {'label': 'Project', 'text': '/srv/work/apps/tether-wt/b774-auto-grant-cap'},
            {'label': 'Branch', 'text': 'b774-auto-grant-cap'},
        ])

    def test_refuses_changed_chrome(self):
        styled = frame('all_120')
        lines = styled.splitlines()
        mutations = {
            'absent footer': '\n'.join(lines[:-1]),
            'cut footer': styled.replace(' new', ' …'),
            'cut chip': styled.replace('Inactive 9 ', 'Inacti›   ', 1),
            'two active chips': styled.replace('\x1b[2m Ready 1', '\x1b[1;4m Ready 1'),
            'only Status': styled.replace('Updated', '       ', 1),
            'unknown status': styled.replace('  Inactive     ', '  Pondered     ', 1),
            'colorless marker': styled.replace('\x1b[1;7m›', '›', 1),
            'two selected rows': styled.replace('      Show more', '  \x1b[1;7m›   Show more\x1b[0m', 1),
            'unknown row': '\n'.join([*lines[:7], '  unexpected'.ljust(78) + DIVIDER, *lines[7:]]),
            'cut title': styled.replace('Group: Project  g', 'Group: Project …', 1),
            'changed lock footer': frame('thread_locked_120').replace('fork', 'kill', 1),
            'changed help row': frame('help_120').replace('Page up', 'Some new key', 1),
        }
        for name, malformed in mutations.items():
            with self.subTest(name=name):
                self.assertNotEqual(malformed, styled)
                self.assertIsNone(center.parse(malformed))

    def test_details_identity_uses_only_task_content(self):
        screen = frame('all_120')
        identity = center.parse(screen)['details']['identity']
        updated = screen.replace('○\x1b[39m Ready', '○\x1b[39m Working').replace('30.6K in', '31.6K in').replace(
            DIVIDER + ' ready', DIVIDER + ' still working')
        details = center.parse(updated)['details']
        original = center.parse(screen)['details']
        self.assertNotEqual(details['status'], original['status'])
        self.assertNotEqual(details['fields'][-1], original['fields'][-1])
        self.assertNotEqual(details['blocks'][1], original['blocks'][1])
        self.assertEqual(details['identity'], identity)
        for field, value in (('gpt-6.2-sol', 'gpt-6.2-astra'), ('max', 'high')):
            with self.subTest(field=field):
                updated = screen.replace(field, value, 1)
                self.assertNotEqual(center.parse(updated)['details']['identity'], identity)

        screen = frame('no_thread_120')
        identity = center.parse(screen)['details']['identity']
        for updated in (
            screen.replace('/tether-wt/send-timing', '/tether-wt/recv-timing'),
            screen.replace(DIVIDER + ' send-timing', DIVIDER + ' recv-timing'),
            screen.replace(DIVIDER + ' Read and implement', DIVIDER + ' Read and verify'),
        ):
            self.assertNotEqual(center.parse(updated)['details']['identity'], identity)

    def test_live_scrolled_lists(self):
        # Live 0.172.0 after Show more: 31 tasks are taller than the pane, so the list scrolls.
        top = center.parse(frame('more_below_120'))
        self.assertEqual((top['more_above'], top['more_below'], top['show_more']), (False, True, None))
        self.assertEqual([len(section['rows']) for section in top['sections']], [27, 1, 1])
        self.assertEqual(top['sections'][-1]['count'], 2)  # its second task is below the visible rows
        # Scrolled down: the first rows' group header is above the pane. Their section is None, not a guess.
        down = center.parse(frame('scrolled_headless_120'))
        self.assertEqual((down['more_above'], down['more_below']), (True, False))
        self.assertEqual((down['sections'][0]['title'], down['sections'][0]['count']), (None, None))
        self.assertEqual(len(down['sections'][0]['rows']), 22)
        # Without the ↑ marker a task with no group above it is refused; text beside ↓ is refused.
        self.assertIsNone(center.parse(frame('scrolled_headless_120').replace('\x1b[2m↑\x1b[0m', ' ', 1)))
        self.assertIsNone(center.parse(frame('more_below_120').replace('\x1b[2m↓\x1b[0m', '\x1b[2m↓\x1b[0m x', 1)))

    def test_complete_section_counts_and_scroll(self):
        styled = frame('all_120')
        full = complete_frame('all_120')
        self.assertIsNone(center.parse(full)['show_more'])
        # Leave the section count as drawn even when only part of the section is visible.
        partial = full.replace('~/apps/tether  9', '~/apps/tether  12', 1).replace(
            '  12\x1b[0m ', '  12\x1b[0m', 1)
        self.assertIsNone(center.parse(partial))
        for arrow, flag in (('↑', 'more_above'), ('↓', 'more_below')):
            scrolled = partial.replace('      \x1b[2mTasks', f'  \x1b[2m{arrow}\x1b[0m   \x1b[2mTasks', 1)
            self.assertTrue(center.parse(scrolled)[flag])
        self.assertEqual(center.parse(styled.replace('~/apps/tether  9', '~/apps/tether  8', 1))
                         ['sections'][0]['count'], 8)

    def test_rows_preserve_order_cursor_and_clock(self):
        def rows(styled):
            return [row for section in center.parse(styled)['sections'] for row in section['rows']]

        styled = frame('all_120')
        original = rows(styled)
        for old, new in (('8s ago', '9s ago'), ('now', 'yesterday')):
            with self.subTest(updated=new):
                tick = rows(styled.replace(old.rjust(9), new.rjust(9), 1))
                index = next(i for i, row in enumerate(original) if row['updated'] == old)
                expected = original.copy()
                expected[index] = dict(original[index], updated=new)
                self.assertEqual(tick, expected)

        for stem, marked in (('cursor_up2_120', ASSESS['name']), ('cursor_show_more_120', None)):
            with self.subTest(stem=stem):
                moved = rows(frame(stem))
                self.assertEqual([row['name'] for row in moved], [row['name'] for row in original])
                self.assertEqual([row['name'] for row in moved if row['selected']], [marked] if marked else [])

        lines = styled.splitlines()
        lines[8], lines[9] = lines[9], lines[8]
        reordered = [row['name'] for row in original]
        reordered[3], reordered[4] = reordered[4], reordered[3]
        self.assertEqual([row['name'] for row in rows('\n'.join(lines))], reordered)

    def test_read_uses_memo_and_limits_refusal_logs(self):
        styled = frame('all_120')
        memo = terminal_input._StatusScreen(ENTRY['id'], styled)
        parsed = center.read(ENTRY, styled, parse_screen=memo.parse)
        self.assertIs(center.read(ENTRY, styled, parse_screen=memo.parse), parsed)
        memo_parse = Mock()
        self.assertIsNone(center.read(dict(ENTRY, agent='claude'), styled, parse_screen=memo_parse))
        self.assertIsNone(center.read(ENTRY, frame('chat_after_new_120'), parse_screen=memo_parse))
        memo_parse.assert_not_called()
        with patch.object(center, '_refusals', set()), patch.object(center.sys, 'stderr', new_callable=io.StringIO) as log:
            for version in ('0.172.0', '0.173.0'):
                for _ in range(2):
                    self.assertIsNone(center.read(dict(ENTRY, agent_version=version), frame('narrow_60')))
                    self.assertIsNone(center.read(dict(ENTRY, agent_version=version), styled.rsplit('\n', 2)[0]))
            self.assertEqual(len(log.getvalue().splitlines()), 4)
            self.assertIn('Tether was checked against Codex 0.172.0.', log.getvalue())


class StatusTests(unittest.TestCase):
    def test_command_center_wins_over_the_waiting_hook(self):
        hooks = terminal_input.claude_hooks
        cache = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CACHE', cache))
        self.enterContext(patch.object(terminal_input, '_attention_seen', {}))
        self.enterContext(patch.object(terminal_input, 'capture_quota_notices'))
        self.enterContext(own_time(hooks, time=Mock(return_value=110)))
        (cache / 'hooks').mkdir()
        (cache / 'hooks' / (ENTRY['thread'] + '.json')).write_text(json.dumps({
            'session_id': ENTRY['thread'], 'agent': 'codex', 'waiting': True, 'busy': True, 'reported_at': 100,
        }))
        self.assertIs(hooks.codex_live(ENTRY)['waiting'], True)

        for stem in ('all_120', 'narrow_60'):
            with self.subTest(stem=stem):
                run = Mock(return_value=SimpleNamespace(stdout=frame(stem)))
                status = terminal_input.live_status(ENTRY, run)
                self.assertEqual(status['state'], 'Idle')
                self.assertIsNone(status['approval'])
                self.assertEqual(status['attention']['reason'], 'command-center')
                self.assertIsNone(needs.summary(status))

        approval = FIXTURES.with_name('codex_0.170.0_working') / 'approval_reply_quotes_status.ansi'
        status = terminal_input.live_status(ENTRY, Mock(return_value=SimpleNamespace(stdout=approval.read_text())))
        self.assertEqual(status['state'], 'Approval')
        self.assertTrue(status['approval']['options'])

    def test_center_is_navigation_when_idle_or_working(self):
        with patch.object(terminal_input, '_attention_seen', {}), patch.object(
                terminal_input.claude_hooks, 'codex_live', return_value=None), patch.object(
                terminal_input, 'capture_quota_notices'):
            ids = []
            # The coordinator reported all_120's footer to Mak as a question (B832): every list screen is navigation.
            for work, screen in ((False, 'all_120'), (True, 'cursor_up2_120'), (False, 'help_120'),
                                 (False, 'thread_locked_120'), (False, 'reference_no_thread_120'),
                                 (False, 'section_paged_120'), (False, 'more_below_120'), (False, 'scrolled_headless_120')):
                with self.subTest(work=work, screen=screen), patch.object(terminal_input, 'transcript_busy', return_value=work):
                    styled = frame(screen)
                    run = Mock(return_value=SimpleNamespace(stdout=styled))
                    status = terminal_input.live_status(ENTRY, run)
                    run.assert_called_once()
                    attention = status['attention']
                    self.assertEqual(status['state'], 'Working' if work else 'Idle')
                    self.assertIsNone(needs.summary(status))
                    self.assertEqual(attention['reason'], 'command-center')
                    self.assertIs(attention['requiresResponse'], False)
                    self.assertEqual(attention['center'], center.parse(styled))
                    self.assertEqual(attention['text'], prompt_actions.plain(styled).strip('\n'))
                    ids.append(attention['id'])
            self.assertEqual(ids[0], ids[1])
            self.assertEqual(len(set(ids)), 3)  # one card each for the list, the help and the lock screen

    def test_unread_center_is_a_quiet_panel(self):
        # The reader refuses a layout it does not know (here: a pane too narrow, a row it has not seen). The screen is
        # still the command center, so it must not reach Mak as a question (B832, coordinator report).
        mangled = frame('all_120').replace('○', '◆', 3)  # a row mark this reader has not seen
        truncated = mangled.rstrip().rsplit('\n', 1)[0]
        for name, styled in (('narrow_60', frame('narrow_60')), ('mangled', mangled),
                             ('select hint', truncated + '\n  Enter to select\n'),
                             ('close hint', mangled + '  esc Close\n')):
            self.assertIsNone(center.parse(styled), name)
            self.assertTrue(center.on_screen(styled), name)
            with self.subTest(name=name), patch.object(terminal_input, '_attention_seen', {}), patch.object(
                    terminal_input.claude_hooks, 'codex_live', return_value=None), patch.object(
                    terminal_input, 'capture_quota_notices'), patch.object(terminal_input, 'transcript_busy', return_value=False):
                run = Mock(return_value=SimpleNamespace(stdout=styled))
                for now in (100.0, 100.0 + terminal_input.ATTENTION_DELAY + 1):
                    with patch.object(terminal_input.time, 'monotonic', return_value=now):
                        status = terminal_input.live_status(ENTRY, run)
                    self.assertEqual(status['state'], 'Idle')
                    self.assertIsNone(needs.summary(status))
                    attention = status['attention']
                    self.assertEqual(attention['reason'], 'command-center')
                    self.assertNotIn('center', attention)
                    self.assertIs(attention['requiresResponse'], False)
                    self.assertEqual(attention['text'], prompt_actions.plain(styled).strip('\n'))
                    self.assertEqual(attention['id'], hashlib.sha256(b'command-center\0unread').hexdigest())

    def test_a_chat_that_quotes_the_title_is_not_the_center(self):
        chat = frame('chat_after_new_120')
        quoted = chat.replace('\n', '\n  Agent command center  Group: Project  g\n', 1)
        self.assertFalse(center.on_screen(quoted))
        self.assertIsNone(center.read(ENTRY, quoted))

    def test_center_task_auth_links_do_not_trigger_sign_in(self):
        url = 'https://auth.openai.com/oauth/authorize'
        original = frame('all_120')
        # Change only the detail text to the right of the divider. The URL fits within the 120-column pane.
        last = original.replace(DIVIDER + ' ready\n', DIVIDER + ' ' + url + '\n')
        prompt = original.replace(
            DIVIDER + ' Reply with the single word ready and\n', DIVIDER + ' ' + url + '\n')
        unread = last.replace('○', '◆', 3)
        for label, styled, recognized in (('Last message', last, True), ('Prompt', prompt, True),
                                          ('Last message', unread, False)):
            with self.subTest(label=label, recognized=recognized):
                self.assertTrue(center.on_screen(styled))
                parsed = center.parse(styled)
                self.assertEqual(parsed is not None, recognized)
                if parsed is not None:
                    block = next(block for block in parsed['details']['blocks'] if block['label'] == label)
                    self.assertIn(url, block['text'])
                plain = prompt_actions.plain(styled)
                self.assertEqual(terminal_input.login_link(plain.splitlines(), 'codex')['url'], url)
                with patch.object(terminal_input, '_attention_seen', {}), patch.object(
                        terminal_input, '_login_progress', {}) as login_state, patch.object(
                        terminal_input.claude_hooks, 'codex_live', return_value=None), patch.object(
                        terminal_input, 'capture_quota_notices'), patch.object(
                        terminal_input, 'transcript_busy', return_value=False):
                    run = Mock(return_value=SimpleNamespace(stdout=styled))
                    statuses = []
                    for now in (100.0, 100.0 + terminal_input.ATTENTION_DELAY + 1):
                        with patch.object(terminal_input.time, 'monotonic', return_value=now):
                            statuses.append(terminal_input.live_status(ENTRY, run))
                    for status in reversed(statuses):
                        self.assertEqual(status['state'], 'Idle')
                        self.assertIsNone(needs.summary(status))
                        self.assertEqual(status['attention']['reason'], 'command-center')
                        self.assertEqual(status['attention'].get('center'), parsed)
                        self.assertNotIn('login', status['attention'])
                        self.assertNotIn('login_result', status)
                    self.assertEqual(login_state, {})

    def test_sign_in_code_request_refuses_codex_before_reading_the_screen(self):
        run = Mock(return_value=SimpleNamespace(stdout=prompt_actions.plain(frame('all_120'))))
        with patch.object(terminal_input, 'verify'), self.assertRaisesRegex(
                RuntimeError, 'The sign-in prompt changed'):
            terminal_input.type_text(ENTRY, 'code', enter=True, run=run,
                                     login_url='https://auth.openai.com/oauth/authorize')
        run.assert_not_called()


class VersionTests(unittest.TestCase):
    """A Codex tab with no conversation has no transcript: the refusal still names the version (B832 live check)."""

    def entry(self, root, exe, *, pid=4321):
        proc = Path(root, 'proc', str(pid))
        proc.mkdir(parents=True)
        os.symlink(exe, proc / 'exe')
        return dict(ENTRY, owner_pid=pid, process_start=pid, transcript=None, agent_version=None)

    def package(self, root, version):
        folder = Path(root, 'lib/@openai/codex-linux-x64')
        (folder / 'vendor/bin').mkdir(parents=True)
        (folder / 'vendor/bin/codex').write_text('')
        (folder / 'package.json').write_text(json.dumps({'name': '@openai/codex', 'version': version}))
        return str(folder / 'vendor/bin/codex')

    def test_version_from_the_running_binary_package(self):
        with tempfile.TemporaryDirectory() as root, patch.object(terminal_input.procinfo, 'ROOT', str(Path(root, 'proc'))), \
                patch.object(terminal_input, '_package_versions', {}):
            entry = self.entry(root, self.package(root, '0.172.0-linux-x64'))
            self.assertEqual(terminal_input._agent_version(entry), '0.172.0')

    def test_the_running_package_wins_over_the_transcript_header(self):
        # Review 19: Codex keeps the first version's session_meta on resume. The running binary drew the screen.
        with tempfile.TemporaryDirectory() as root, patch.object(terminal_input.procinfo, 'ROOT', str(Path(root, 'proc'))), \
                patch.object(terminal_input, '_package_versions', {}):
            transcript = Path(root, 'rollout.jsonl')
            transcript.write_text(json.dumps({'type': 'session_meta', 'payload': {'cli_version': '0.170.0'}}) + '\n')
            exe = self.package(root, '0.172.0-linux-x64')
            entry = dict(self.entry(root, exe), transcript=str(transcript))
            self.assertEqual(terminal_input._agent_version(entry), '0.172.0')
            self.assertEqual(center.refusal(entry, 'list'), 'Tether cannot read this command center in Codex 0.172.0.')
            self.assertIn('Codex 0.172.0 may have changed the screen.', terminal_input.menu_refusal(entry))
            # The header is the fallback when the package cannot be read.
            entry = dict(self.entry(root, exe + ' (deleted)', pid=4322),
                         transcript=str(transcript))
            self.assertEqual(terminal_input._agent_version(entry), '0.170.0')

    def test_a_replaced_binary_names_no_version(self):
        with tempfile.TemporaryDirectory() as root, patch.object(terminal_input.procinfo, 'ROOT', str(Path(root, 'proc'))), \
                patch.object(terminal_input, '_package_versions', {}):
            entry = self.entry(root, self.package(root, '0.172.0-linux-x64') + ' (deleted)')
            self.assertIsNone(terminal_input._agent_version(entry))


class ReadOnlyTests(unittest.TestCase):
    def test_module_has_no_send_function(self):
        self.assertFalse(hasattr(center, 'act'))
        source = Path(center.__file__).read_text(encoding='utf-8')
        self.assertNotIn('send-keys', source)
        self.assertNotIn('send_keys', source)

    def test_removed_post_route_returns_not_found(self):
        for action in ({'action': 'select', 'row': None}, {'action': 'scroll', 'direction': 'Down'}):
            with self.subTest(action=action['action']):
                payload = json.dumps({
                    'session': ENTRY['id'], 'thread': ENTRY['thread'], 'state': 'list',
                    'digest': '0' * 64, **action,
                }).encode()
                handler = object.__new__(server.Handler)
                handler.path = '/mobile/api/command-center'
                handler.rfile = io.BytesIO(payload)
                handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test', 'X-Codex-Mobile': '1',
                                   'Content-Length': str(len(payload))}
                handler.respond = Mock()
                handler.deny = Mock(return_value=False)
                with patch.object(server, 'choose', side_effect=AssertionError('Unknown route chose a pane')):
                    handler.do_POST()
                handler.respond.assert_called_once_with(404, {'error': 'Not found'})
                handler.deny.assert_not_called()


B, E, ACCENT = '\x1b[1m', '\x1b[0m', '\x1b[1m\x1b[38;5;75m'
TITLE = f'  🔒  {B}This conversation is open in another app{E}'
MESSAGE = f'      \x1b[2mClose it there and press R to continue here.{E}'


def lock_screen(*card):
    """thread_locked_120 with its lock card (the last four rows) drawn in another layout."""
    return '\n'.join([*frame('thread_locked_120').rstrip('\n').split('\n')[:-4], *card]) + '\n'


# Live captures of Codex 0.172.0's lock card at 60, 44 and 30 columns (two throwaway tabs, one task). The 60-column
# one matches rendering_tests.rs external_writer_command_center_60. The remapped Left key is from
# background_exit_tests.rs external_writer_view_respects_remapped_left, with the glyphs a live tmux capture shows.
LOCK_LAYOUTS = {
    'live, 60 columns': frame('thread_locked_60'),
    'live, 44 columns': frame('thread_locked_44'),
    'live, 30 columns': frame('thread_locked_30'),
    'remapped Left key': lock_screen(
        f'{TITLE}{" " * 46}{ACCENT}r{E} to retry', MESSAGE, '',
        f'   {B}r{E} retry   {B}f{E} fork   {B}esc{E} command center   {B}^c/q{E} exit   {B}←{E} transcript'),
    # A later Codex may reword the key row or the title (advisor replay): the card's place still marks it.
    'changed key row': lock_screen(
        f'{TITLE}{" " * 46}{ACCENT}r{E} to retry', MESSAGE, '',
        f'   {B}r{E} retry   {B}k{E} kill   {B}←/esc{E} command center   {B}^c/q{E} exit'),
    'reworded title': lock_screen(
        f'  🔒  {B}This task is open in another window{E}', MESSAGE, '', f'   {B}r{E} retry   {B}f{E} fork   {B}←/esc{E} command center'),
    # Codex 0.172.0 draws provider errors with the same 🔒 card (rendering_tests.rs provider_errors snapshot), so the
    # card's cause is unclear: the heading stays neutral.
    'provider unavailable, 80 columns': lock_screen(
        f'  🔒   {B}Model provider unavailable{E}',
        '      \x1b[2mThis chat uses model provider “old-provider”, which is no longer',
        f'      configured. Restore this provider’s configuration to continue.{E}', '',
        f'  {B}c{E} continue in new chat · {B}n{E} start fresh · {B}←{E} command center · {B}esc{E} other chats'),
    'new chat needed, 40 columns': lock_screen(
        f'  🔒   {B}Continue in a new chat{E}', '      \x1b[2mThis chat uses Team Gateway, but',
        '      Codex now uses Amazon Bedrock', '      Runtime, so this chat is read-', f'      only.{E}', '',
        f'  {B}c{E} continue in new chat · {B}n{E} start fresh', f'  · {B}←{E} command center · {B}esc{E} other chats'),
}


def chat_with_draft(*draft, footer=None):
    """chat_after_new_120 with a draft in its composer in place of the placeholder row."""
    rows = frame('chat_after_new_120').rstrip('\n').split('\n')
    at = next(index for index, row in enumerate(rows) if 'Ask Codex to do anything' in row)
    tail = rows[at + 1:] if footer is None else ['', *footer]
    return '\n'.join([*rows[:at], *draft, *tail]) + '\n'


ULTRA = (Path(__file__).with_name('test_fixtures') / 'pickers' / 'codex_0.170.0_receipt_ultra_120x40.txt').read_text()
LOCK_ROW = '  🔒  This conversation is open in another app'


def pasted_card(name):
    """A live capture's card and key rows as plain text, as a paste into the composer shows them."""
    rows = prompt_actions.plain(frame(name)).rstrip().split('\n')
    return rows[next(at for at, row in enumerate(rows) if '🔒' in row):]

# Review 19 R8: a live draft that holds a 🔒 row is a chat, not a blocked card.
DRAFTS = {
    'Ultra draft, 🔒 on line 2': ULTRA.replace('» Ask Codex to do anything', '» quoting the card:\n' + LOCK_ROW),
    'draft, blank line before 🔒': chat_with_draft('› quoting the card:', '', LOCK_ROW),
    # Not from the review: the same draft typed mid-turn, under the queue hint.
    'queued draft, blank line before 🔒': chat_with_draft(
        '› next step:', '', LOCK_ROW, footer=['  tab to queue message                                   ⚠ 4 warnings · f2 to view']),
    # Review 20 R8: Codex 0.172.0 composer footers that the composer reader does not know (chat_composer.rs snapshots
    # footer_mode_hidden_while_typing, footer_collapse_queue_full, footer_collapse_queue_mode_only). Key hints are bold.
    'idle footer, 100% context left': chat_with_draft(
        '› quoting the card:', '', LOCK_ROW, footer=[' ' * 81 + '100% context left']),
    'queue footer with context': chat_with_draft(
        '› next step:', '', LOCK_ROW, footer=[f'  {B}tab{E} to queue message' + ' ' * 80 + '98% context left']),
    '30 columns, tab to queue': chat_with_draft(
        '› next step:', '', '  🔒  This conversation is', '  open in another app', footer=[f'  {B}tab{E} to queue']),
    # Not from the review: Plan mode's queue footer, and a draft that also quotes the card's key row.
    'Plan mode queue footer': chat_with_draft(
        '› next step:', '', LOCK_ROW, footer=[f'  {B}tab{E} to queue message' + ' ' * 69 + 'Plan mode · 98% context left']),
    'draft quoting the key row too': chat_with_draft(
        '› quoting the card:', '', LOCK_ROW, footer=['   r retry   f fork   ←/esc command center   ^c/q exit']),
    # Review 21 R8: the whole live card pasted into an unsent draft with tui.status_line = [] (no footer under it). At
    # 120 columns its text equals the known lock card exactly. Neighbor: the same paste at 44 columns.
    'pasted lock card, 120 columns': chat_with_draft('› quoting the card:', *pasted_card('thread_locked_120'), footer=[]),
    'pasted lock card, 44 columns': chat_with_draft('› quoting the card:', *pasted_card('thread_locked_44'), footer=[]),
}


class LockLayoutTests(unittest.TestCase):
    """Review 18 R8: a lock card in a layout the reader does not know must not fall back to the generic key card."""

    def status(self, styled, entry=ENTRY):
        with patch.object(terminal_input, '_attention_seen', {}), patch.object(
                terminal_input.claude_hooks, 'codex_live', return_value=None), patch.object(
                terminal_input, 'capture_quota_notices'), patch.object(terminal_input, 'transcript_busy', return_value=False):
            run = Mock(return_value=SimpleNamespace(stdout=styled))
            # The generic card waits ATTENTION_DELAY before it shows: read again after it.
            for now in (100.0, 100.0 + terminal_input.ATTENTION_DELAY + 1):
                with patch.object(terminal_input.time, 'monotonic', return_value=now):
                    status = terminal_input.live_status(entry, run)
            return status

    def test_known_layout_still_parses(self):
        self.assertEqual(center.parse(frame('thread_locked_120'))['state'], 'locked')

    def test_other_layouts_are_quiet_and_unread(self):
        for name, styled in LOCK_LAYOUTS.items():
            with self.subTest(name=name):
                self.assertIsNone(center.parse(styled))
                status = self.status(styled)
                attention = status['attention']
                self.assertEqual(status['state'], 'Idle')
                self.assertIsNone(needs.summary(status))
                self.assertEqual(attention['reason'], 'command-center')
                self.assertIs(attention['requiresResponse'], False)
                self.assertNotIn('center', attention)
                self.assertEqual(attention['unread'], {
                    'kind': 'blocked', 'message': 'Tether cannot read this screen in Codex 0.172.0.'})
                self.assertEqual(attention['id'], hashlib.sha256('command-center\0unread\0blocked'.encode()).hexdigest())

    def test_a_chat_that_quotes_the_lock_card_is_not_the_lock(self):
        chat = frame('chat_after_new_120').rstrip('\n').split('\n')
        card = frame('thread_locked_120').rstrip('\n').split('\n')[-4:]
        quoted = '\n'.join([*chat[:-6], *card, *chat[-6:]]) + '\n'
        self.assertIsNone(center.unread(ENTRY, quoted))
        self.assertIsNone(center.read(ENTRY, quoted))
        self.assertNotEqual((self.status(quoted).get('attention') or {}).get('reason'), 'command-center')


class DraftTests(unittest.TestCase):
    def test_a_live_draft_with_a_lock_row_is_a_chat(self):
        for name, screen in DRAFTS.items():
            with self.subTest(name=name):
                self.assertIn('  🔒  ', screen)
                self.assertIsNone(center.unread(ENTRY, screen))
                self.assertIsNone(center.read(ENTRY, screen))
                status = LockLayoutTests().status(screen)
                self.assertNotEqual((status.get('attention') or {}).get('reason'), 'command-center')


class CardChromeTests(unittest.TestCase):
    """Review 20: a blocked card needs Codex's own chrome. Its title is bold, its message dim, and its key rows are bold
    keys with plain labels (rendering.rs card_lines, footer_lines); a typed draft is plain text."""

    card = LOCK_LAYOUTS['remapped Left key']

    def test_the_card_is_blocked(self):
        self.assertEqual(center.unread(ENTRY, self.card)['kind'], 'blocked')

    def test_without_the_chrome_it_is_not(self):
        title = f'{B}This conversation is open in another app{E}'
        keys = f'   {B}r{E} retry   {B}f{E} fork   {B}esc{E} command center   {B}^c/q{E} exit   {B}←{E} transcript'
        cases = {
            'plain title': self.card.replace(title, 'This conversation is open in another app'),
            'half bold title': self.card.replace(title, f'This conversation is {B}open in another app{E}'),
            'search match title': self.card.replace(title, f'\x1b[1;7mThis conversation is open in another app{E}'),
            'plain key row': self.card.replace(keys, prompt_actions.plain(keys)),
            'one key item': self.card.replace(keys, f'   {B}r{E} retry'),
            'bold label': self.card.replace(keys, f'   {B}r retry{E}   {B}f{E} fork'),
            'plain message': self.card.replace(MESSAGE, prompt_actions.plain(MESSAGE)),
            # A bold markdown line in Codex's transcript pager (pager_overlay.rs): its dim rule row and dim key hints.
            'transcript pager': lock_screen(
                f'{TITLE}', MESSAGE, '', '\x1b[2m' + '─' * 108 + f' 100% ─{E}',
                f'\x1b[2m  {B}↑{E}\x1b[2m/{B}↓{E}\x1b[2m to scroll   {B}pgup{E}\x1b[2m/{B}pgdn{E}\x1b[2m to page{E}',
                f'\x1b[2m  {B}q{E}\x1b[2m close{E}'),
        }
        for name, screen in cases.items():
            with self.subTest(name=name):
                self.assertNotEqual(screen, self.card)
                self.assertIsNone(center.unread(ENTRY, screen))
                self.assertNotEqual((LockLayoutTests().status(screen).get('attention') or {}).get('reason'), 'command-center')


class RefusalMessageTests(unittest.TestCase):
    """Review 18: the card names the Codex version that the reader refused, as the server log does."""

    def test_message_names_the_version(self):
        changed_footer = frame('all_120').replace(' new', ' …')
        changed_help = frame('help_120').replace('Page up', 'Some new key', 1)
        cases = {
            ('0.173.0', changed_footer): ('list', 'Tether cannot read this command center in Codex 0.173.0. '
                                                  'Tether was checked against Codex 0.172.0.'),
            ('0.173.0', changed_help): ('list', 'Tether cannot read this command center in Codex 0.173.0. '
                                                'Tether was checked against Codex 0.172.0.'),
            ('0.172.0', frame('narrow_60')): ('list', 'Tether cannot read this command center in Codex 0.172.0.'),
            ('0.173.0', LOCK_LAYOUTS['remapped Left key']): (
                'blocked', 'Tether cannot read this screen in Codex 0.173.0. Tether was checked against Codex 0.172.0.'),
        }
        for (version, styled), (kind, message) in cases.items():
            with self.subTest(version=version, kind=kind, message=message):
                self.assertIsNone(center.parse(styled))
                self.assertEqual(center.unread(dict(ENTRY, agent_version=version), styled), {'kind': kind, 'message': message})

    def test_unknown_version_says_so(self):
        with patch.object(terminal_input, '_agent_version', return_value=None):
            self.assertEqual(center.unread(ENTRY, frame('narrow_60'))['message'],
                             'Tether cannot read this command center, and cannot tell which Codex version runs here. '
                             'Tether was checked against Codex 0.172.0.')

    def test_screens_that_are_not_the_center(self):
        self.assertIsNone(center.unread(ENTRY, frame('chat_after_new_120')))
        self.assertIsNone(center.unread(dict(ENTRY, agent='claude'), frame('narrow_60')))

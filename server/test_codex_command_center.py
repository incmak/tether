import unittest_isolated  # noqa: F401

from collections import deque
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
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
OPEN_REFUSAL = 'Tether cannot tell this task from another one here. Open it in the terminal view.'


def frame(stem):
    return (FIXTURES / (stem + '.ansi')).read_text(encoding='utf-8')


def complete_frame(stem):
    return frame(stem).replace('Show more', ' ' * len('Show more'))


def open_refusal(screen, target):
    section, name, occurrence = (target[key] for key in ('section', 'name', 'occurrence'))
    return next(row['open_refusal'] for group in center.parse(screen)['sections'] if group['title'] == section
                for row in group['rows'] if (row['name'], row['occurrence']) == (name, occurrence))


def selected(styled, title, occurrence=0):
    """Move the fixture's Show more cursor to an unselected task in its left pane."""
    lines = styled.splitlines()
    candidates = []
    for index, line in enumerate(lines):
        left, divider, right = line.partition(DIVIDER)
        plain = prompt_actions.plain(left)
        if plain.startswith('  ›   Show more'):
            lines[index] = '  ' + plain[2:].replace('›', ' ', 1) + divider + right
        if re.match(r'    [○●] ' + re.escape(title) + r'(?: |$)', plain):
            candidates.append((index, plain, divider, right))
    index, plain, divider, right = candidates[occurrence]
    lines[index] = '  \x1b[1;7m›' + plain[3:] + '\x1b[0m' + divider + right
    return '\n'.join(lines)


class ParseTests(unittest.TestCase):
    def test_loading_more_row(self):
        # Codex 0.172.0 shows "Loading more…" in place of Show more while the next page loads (captured live).
        loading = center.parse(frame('loading_more_120'))
        self.assertEqual(loading['show_more'], {'selected': True, 'loading': True})
        self.assertEqual([(group['count'], group['total']) for group in loading['sections']], [(1, 5)])
        self.assertEqual(loading['sections'][0]['rows'][0]['open_refusal'], OPEN_REFUSAL)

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
                   'loading_more_120'}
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

    def test_digest_tracks_order_without_following_cursor_or_clock(self):
        styled = frame('all_120')
        digest = center.parse(styled)['digest']
        self.assertEqual(digest, center.parse(styled.replace('8s ago', '9s ago'))['digest'])
        self.assertEqual(digest, center.parse(styled.replace('      now', 'yesterday', 1))['digest'])
        self.assertEqual(digest, center.parse(frame('cursor_up2_120'))['digest'])
        self.assertEqual(digest, center.parse(frame('cursor_show_more_120'))['digest'])
        lines = styled.splitlines()
        lines[8], lines[9] = lines[9], lines[8]
        self.assertNotEqual(digest, center.parse('\n'.join(lines))['digest'])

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


class Replay:
    def __init__(self, *frames, copy_mode_after=None):
        self.frames = deque(frames)
        self.current = None
        self.keys = []
        self.guarded_keys = []
        self.copy_mode_after = copy_mode_after
        self.captures = 0

    def __call__(self, command, **kwargs):
        assert command[0] == paths.TMUX
        if command[1:] == ['capture-pane', '-p', '-e', '-t', ENTRY['id']]:
            self.captures += 1
            if self.frames:
                self.current = self.frames.popleft()
            assert self.current is not None
            return SimpleNamespace(stdout=self.current)
        pane = ENTRY['id']
        assert command[1:-1] == ['if-shell', '-F', '-t', pane, '#{pane_in_mode}', 'display-message -p in-mode'], command
        send = command[-1].split()
        assert send[:3] == ['send-keys', '-t', pane] and len(send) == 4, command
        key = send[-1]
        assert key in {'Up', 'Down', 'Tab', 'BTab', 'Enter', 'Escape', 'n', 'g', 'r', 'f'}, command
        self.guarded_keys.append(key)
        if len(self.keys) == self.copy_mode_after:
            return SimpleNamespace(stdout='in-mode\n')
        self.keys.append(key)
        return SimpleNamespace(stdout='')


class ActionTests(unittest.TestCase):
    def action(self, replay, action, state='list', entry=ENTRY, **fields):
        if action == 'open' and 'digest' not in fields:
            fields['digest'] = center.parse(replay.frames[0])['digest']  # the card's digest: the first frame
        center.act(entry, dict(state=state, action=action, **fields), run=replay, sleep=lambda _: None)

    def test_select_moves_down_across_groups_and_waits_out_a_tick(self):
        start = selected(frame('cursor_show_more_120'), 'Review evidence and decide')
        replay = Replay(start, start.replace('35s ago', '36s ago'), frame('cursor_up2_120'), frame('all_120'))
        self.action(replay, 'select', row=REPLY, digest='0' * 64)
        self.assertEqual(replay.keys, ['Down', 'Down'])
        self.assertEqual(replay.captures, 4)

    def test_select_uses_occurrence_when_moving_up(self):
        original = frame('working_120')
        title = 'Read and implement the spec in /srv/work/apps…'
        start = selected(original, 'Review B805 Claude canary')
        target_frame = selected(original, title, occurrence=1)
        replay = Replay(start, target_frame)
        self.action(replay, 'select', row=dict(section='~/apps/tether', name=title, occurrence=1))
        self.assertEqual(replay.keys, ['Up'])

    def test_select_refuses_when_target_vanishes(self):
        replay = Replay(frame('cursor_up2_120'), frame('filter_inactive_120'))
        with self.assertRaisesRegex(center.Changed, r'Pick the task again.*Codex 0\.172\.0'):
            self.action(replay, 'select', row=REPLY)
        self.assertEqual(replay.keys, ['Down'])

    def test_open_rechecks_the_cursor_and_digest(self):
        original = complete_frame('all_120')
        digest = center.parse(original)['digest']
        for changed in (complete_frame('cursor_up2_120'), original.replace('Build iPad tab row', 'Build new tab row ')):
            with self.subTest(changed=center.parse(changed)['digest']):
                replay = Replay(original, changed)
                with self.assertRaisesRegex(center.Changed, 'Pick the task again'):
                    self.action(replay, 'open', digest=digest, row=REPLY)
                self.assertEqual(replay.keys, [])
                self.assertEqual(replay.captures, 2)

    def test_open_refuses_full_title_twins_behind_show_more(self):
        # The reviewer's round-4 replay: two tasks with one full title, one loaded at a time above Show more. The rows,
        # the counts and the digest stay equal, so only the Show more row can refuse it.
        shown = frame('all_120')
        twin = shown  # the same screen text, now from the other thread
        self.assertIsNotNone(center.parse(shown)['show_more'])
        self.assertEqual(center.parse(shown)['digest'], center.parse(twin)['digest'])
        self.assertEqual(open_refusal(shown, REPLY), OPEN_REFUSAL)
        for frames in ((shown, twin, frame('chat_after_new_120')), (complete_frame('all_120'), twin)):
            with self.subTest(first_complete=frames[0] != shown):
                replay = Replay(*frames)
                with self.assertRaisesRegex(center.Changed, re.escape(OPEN_REFUSAL)):
                    self.action(replay, 'open', row=REPLY)
                self.assertEqual(replay.keys, [])

    def test_open_refuses_while_codex_loads_more(self):
        loading = frame('loading_more_120')
        section = center.parse(loading)['sections'][0]
        row = {'section': section['title'], 'name': section['rows'][0]['name'], 'occurrence': 0}
        self.assertEqual(open_refusal(loading, row), OPEN_REFUSAL)
        replay = Replay(loading, loading)
        with self.assertRaisesRegex(center.Changed, re.escape(OPEN_REFUSAL)):
            self.action(replay, 'open', row=row)
        self.assertEqual(replay.keys, [])

    def test_open_refuses_a_filter_that_hides_a_twin(self):
        # The reviewer's 80-column Ready-filter replay: two tasks named "Run sleep command" in one group, only the Ready
        # one shown. A status change swaps which one Ready shows; the frame and digest stay equal. No Show more here.
        lines = frame('all_80').splitlines()
        lines[1] = lines[1].replace('\x1b[1;4m All 21 ', '\x1b[2m All 21 ').replace('\x1b[2m Ready 1 ', '\x1b[1;4m Ready 1 ')
        header, ready = lines[26], lines[27]
        name = 'Run sleep command'
        row = {'section': '/tmp/agent-00000/s/000000000000/scratchpad/b832-codex/', 'name': name, 'occurrence': 0}
        for count in ('1 of 2', '1'):
            with self.subTest(header=count):
                filtered = lines[:4] + [header.replace('  2\x1b[0m', f'  {count}\x1b[0m'), ready] + [''] * 33 + lines[39:]
                screen = selected('\n'.join(filtered), name)
                parsed = center.parse(screen)
                self.assertEqual(next(chip['name'] for chip in parsed['filters'] if chip['selected']), 'Ready')
                self.assertEqual(([s['title'] for s in parsed['sections']], parsed['show_more'], parsed['more_below']),
                                 ([row['section']], None, False))
                self.assertEqual(open_refusal(screen, row), OPEN_REFUSAL)
                swapped = screen  # the same row text, now the other twin
                replay = Replay(screen, swapped, frame('chat_after_new_120'))
                with self.assertRaisesRegex(center.Changed, re.escape(OPEN_REFUSAL)):
                    self.action(replay, 'open', row=row)
                self.assertEqual(replay.keys, [])

    def test_open_checks_the_details_identity_before_enter(self):
        screen = complete_frame('all_120')
        identity = center.parse(screen)['details']['identity'].upper()
        replay = Replay(screen, screen, frame('chat_after_new_120'))
        self.action(replay, 'open', row=REPLY, identity=identity)
        self.assertEqual(replay.keys, ['Enter'])
        # The details pane disappeared while the same row stayed marked.
        no_details = '\n'.join(line.partition(DIVIDER)[0] + (DIVIDER if DIVIDER in line else '')
                               for line in screen.splitlines())
        self.assertIsNone(center.parse(no_details)['details'])
        replay = Replay(screen, no_details)
        with self.assertRaisesRegex(center.Changed, 'The task details changed. Pick the task again.'):
            self.action(replay, 'open', row=REPLY, identity=identity)
        self.assertEqual(replay.keys, [])

    def test_open_refuses_partial_list_with_one_twin_visible_at_a_time(self):
        name = 'Read and implement the spec in /srv/work/apps/…'
        row = dict(ASSESS, name=name)
        lines = frame('all_80').splitlines()
        first, second = [index for index, line in enumerate(lines) if name in line]
        other_twin = lines[second]
        del lines[second]
        before = selected('\n'.join(lines), name)
        lines[first] = other_twin
        after = selected('\n'.join(lines), name)
        self.assertNotEqual(before, after)
        self.assertEqual(center.parse(before)['digest'], center.parse(after)['digest'])
        for index, (screen, next_screen) in enumerate(((before, after), (after, before))):
            with self.subTest(visible_twin=index):
                self.assertEqual(open_refusal(screen, row), OPEN_REFUSAL)
                replay = Replay(screen, next_screen, frame('chat_after_new_120'))
                with self.assertRaisesRegex(center.Changed, re.escape(OPEN_REFUSAL) + r'.*Codex 0\.172\.0'):
                    self.action(replay, 'open', row=row, digest=center.parse(screen)['digest'])
                self.assertEqual(replay.keys, [])
                self.assertEqual(replay.captures, 1)

    def test_open_refusal_matches_the_parse_for_complete_and_partial_lists(self):
        full = complete_frame('all_120')
        clipped = dict(ASSESS, name='Read and implement the spec in /srv/work/apps…')
        name = 'Build iPad tab row'
        twins = full.replace('Review evidence and decide', name.ljust(len('Review evidence and decide')), 1)
        wrong_details = full.replace('Reply ready\x1b[0m', 'Another task\x1b[0m', 1)
        for label, screen, row in (
            ('clipped title', full, clipped),
            ('both twins', twins, dict(ASSESS, name=name)),
            ('second twin', twins, dict(ASSESS, name=name, occurrence=1)),
            ('wrong details title', wrong_details, REPLY),
            ('show more', frame('all_120'), REPLY),
            ('group k of n', full.replace('~/apps/tether  9', '~/apps/tether  9 of 10', 1)
             .replace(' of 10\x1b[0m' + ' ' * 6, ' of 10\x1b[0m', 1), REPLY),
            ('more above', full.replace('      \x1b[2mTasks', '  \x1b[2m↑\x1b[0m   \x1b[2mTasks', 1), REPLY),
            ('more below', full.replace('      \x1b[2mTasks', '  \x1b[2m↓\x1b[0m   \x1b[2mTasks', 1), REPLY),
        ):
            with self.subTest(label=label):
                self.assertEqual(open_refusal(screen, row), OPEN_REFUSAL)
                replay = Replay(screen)
                with self.assertRaisesRegex(center.Changed, re.escape(OPEN_REFUSAL)):
                    self.action(replay, 'open', row=row)
                self.assertEqual(replay.keys, [])
        self.assertIsNone(open_refusal(full, REPLY))
        replay = Replay(full, full, frame('chat_after_new_120'))
        self.action(replay, 'open', row=REPLY)
        self.assertEqual(replay.keys, ['Enter'])

    def test_open_rechecks_completeness_and_details_title_before_enter(self):
        full = complete_frame('all_120')
        start = complete_frame('cursor_up2_120')
        for changed in (full.replace('      \x1b[2mTasks', '  \x1b[2m↓\x1b[0m   \x1b[2mTasks', 1),
                        full.replace('Reply ready\x1b[0m', 'Another task\x1b[0m', 1)):
            with self.subTest(more_below=center.parse(changed)['more_below']):
                self.assertEqual(center.parse(changed)['digest'], center.parse(full)['digest'])
                self.assertIsNone(open_refusal(full, REPLY))
                self.assertEqual(open_refusal(changed, REPLY), OPEN_REFUSAL)
                for frames, keys in (((full, changed), []), ((start, full, changed), ['Down'])):
                    replay = Replay(*frames)
                    with self.assertRaisesRegex(center.Changed, re.escape(OPEN_REFUSAL)):
                        self.action(replay, 'open', row=REPLY, digest=center.parse(full)['digest'])
                    self.assertEqual(replay.keys, keys)

    def test_slow_open_waits_for_the_next_screen(self):
        current = complete_frame('all_120')
        replay = Replay(current, current, *[current] * 20, frame('chat_after_new_120'))
        self.action(replay, 'open', row=REPLY)
        self.assertEqual(replay.keys, ['Enter'])
        replay = Replay(current, current, *[current] * (center.LEAVE + 1))
        with self.assertRaisesRegex(center.Changed, 'did not show the next screen'):
            self.action(replay, 'open', row=REPLY)
        self.assertEqual(replay.keys, ['Enter'])

    def test_new_accepts_the_folder_trust_menu(self):
        trust = ('  Trust this folder? Codex can read, edit, and run files here.\n\n'
                 '› 1. Trust and continue\n  2. Back to Agent Command Center\n\n  enter continue · esc back\n')
        replay = Replay(frame('no_thread_120'), trust)
        self.action(replay, 'new', folder='/srv/work/apps/tether-wt/send-timing')
        self.assertEqual(replay.keys, ['n'])

    def test_new_requires_the_folder_shown_on_the_button(self):
        folder = REPLY['section'].rstrip('/')
        chat = frame('chat_after_new_120')
        replay = Replay(frame('cursor_up2_120'))
        with self.assertRaisesRegex(center.Changed, 'The marked task changed. Check the folder on the New button'):
            self.action(replay, 'new', folder=folder)
        self.assertEqual(replay.keys, [])
        for screen in ('all_120', 'cursor_up1_120'):
            with self.subTest(screen=screen):
                replay = Replay(frame(screen), chat)
                self.action(replay, 'new', folder=folder)
                self.assertEqual(replay.keys, ['n'])

    def test_new_requires_a_marked_task_and_a_visible_project(self):
        narrow = frame('all_80')
        stale_folder = REPLY['section'].rstrip('/')
        moved = selected(narrow, 'Build B774 auto-grant cap')
        for label, screen, folder in (
            ('stale null folder', moved, None),  # replay the old payload at the action boundary
            ('different project, hidden details', moved, stale_folder),
            ('same project, hidden details', selected(narrow, 'Reply ready'), stale_folder),
            ('Show more marked', frame('cursor_show_more_120'), stale_folder),
            ('missing Project block', frame('all_120').replace('Project\x1b[0m', 'Folder \x1b[0m', 1), stale_folder),
        ):
            with self.subTest(label=label):
                self.assertIsNotNone(center.parse(screen))
                replay = Replay(screen, frame('chat_after_new_120'))
                with self.assertRaisesRegex(center.Changed, 'Codex does not show which folder the new task starts in'):
                    self.action(replay, 'new', folder=folder)
                self.assertEqual(replay.keys, [])

    def test_scroll_marks_the_edge_row_then_moves_past_it(self):
        # Live 0.172.0: the cursor on the top visible row of a scrolled list, then one Up shows the row above it.
        edge, after = frame('scroll_edge_120'), frame('scroll_after_up_120')
        replay = Replay(edge, edge, after)
        self.action(replay, 'scroll', direction='Up')
        self.assertEqual(replay.keys, ['Up'])
        # A wrap to the other end of the list (the cursor on Show more) is not a scroll.
        replay = Replay(edge, edge, *[frame('scrolled_headless_120')] * center.SETTLE)
        with self.assertRaisesRegex(center.Changed, 'Could not confirm'):
            self.action(replay, 'scroll', direction='Up')
        self.assertEqual(replay.keys, ['Up'])
        # No marker, no key: the top of an unscrolled list would wrap.
        replay = Replay(frame('all_120'))
        with self.assertRaisesRegex(center.Changed, 'no more tasks'):
            self.action(replay, 'scroll', direction='Up')
        self.assertEqual(replay.keys, [])

    def test_open_accepts_chat_lock_and_resume_menu(self):
        menu = '  Working directory · resume\n\n› 1. Use the recorded directory\n  2. Use this directory\n'
        for after in (frame('chat_after_new_120'), frame('thread_locked_120'), menu):
            with self.subTest(final=after.splitlines()[-1]):
                current = complete_frame('all_120')
                replay = Replay(complete_frame('cursor_up2_120'), current, current, after)
                self.action(replay, 'open', digest=center.parse(current)['digest'].upper(), row=REPLY)
                self.assertEqual(replay.keys, ['Down', 'Enter'])

    def test_filter_uses_both_shortest_directions(self):
        original = frame('all_120')
        reverse = Replay(original, frame('filter_inactive_120'))
        self.action(reverse, 'filter', name='Inactive', digest='0' * 64)
        self.assertEqual(reverse.keys, ['BTab'])
        forward = Replay(original, frame('filter_needs_you_120'), frame('filter_working_120'))
        self.action(forward, 'filter', name='Working')
        self.assertEqual(forward.keys, ['Tab', 'Tab'])

    def test_copy_mode_before_second_key_stops_the_action(self):
        full = complete_frame('all_120')
        replay = Replay(complete_frame('cursor_up2_120'), full, full, copy_mode_after=1)
        with self.assertRaisesRegex(center.Changed, 'The terminal is in copy mode. Leave it, then try again'):
            self.action(replay, 'open', row=REPLY, identity=center.parse(frame('all_120'))['details']['identity'])
        self.assertEqual(replay.guarded_keys, ['Down', 'Enter'])
        self.assertEqual(replay.keys, ['Down'])
        self.assertEqual(replay.captures, 3)

    def test_more_requires_a_change_beyond_clock_ticks(self):
        before = frame('cursor_show_more_120')
        replay = Replay(frame('all_120'), before, before, before.replace('35s ago', '38s ago'),
                        frame('show_more_loaded_120'))
        self.action(replay, 'more')
        self.assertEqual(replay.keys, ['Down', 'Enter'])
        self.assertEqual(replay.captures, 5)
        replay = Replay(before, before, before.replace('35s ago', '38s ago'))
        with self.assertRaisesRegex(center.Changed, 'Could not confirm'):
            self.action(replay, 'more')
        self.assertEqual(replay.keys, ['Enter'])
        self.assertEqual(replay.captures, 2 + center.SETTLE)

    def test_more_sends_no_key_while_codex_loads(self):
        # The reviewer's cases: the request starts on "Loading more…", or Show more turns into it before Enter.
        before = frame('cursor_show_more_120')
        # The reviewer's round-5 case: Loading more… shows after the first Down; no second Down may follow.
        loading_after_down = frame('cursor_up1_120').replace('Show more    ', 'Loading more…', 1)
        self.assertTrue(center.parse(loading_after_down)['show_more']['loading'])
        replay = Replay(frame('cursor_up2_120'), loading_after_down)
        with self.assertRaisesRegex(center.Changed, 'still loading more tasks'):
            self.action(replay, 'more')
        self.assertEqual(replay.keys, ['Down'])
        for frames in ((frame('loading_more_120'),), (before, frame('loading_more_120'))):
            with self.subTest(frames=len(frames)):
                replay = Replay(*frames)
                with self.assertRaisesRegex(center.Changed, 'still loading more tasks'):
                    self.action(replay, 'more')
                self.assertEqual(replay.keys, [])

    def test_more_waits_while_codex_shows_loading_more(self):
        # The live "Loading more…" frame comes from another list, so its digest differs: only the loading flag may
        # keep More waiting. The key goes once; the action ends on the loaded list.
        before = frame('cursor_show_more_120')
        replay = Replay(before, before, frame('loading_more_120'), frame('loading_more_120'), frame('show_more_loaded_120'))
        self.action(replay, 'more')
        self.assertEqual(replay.keys, ['Enter'])
        self.assertEqual(replay.captures, 5)

    def test_group_back_and_close(self):
        home, chat = frame('all_120'), frame('chat_after_new_120')
        for action, state, before, after, key in (
            ('group', 'list', home, frame('group_directory_scrolled_120'), 'g'),
            ('back', 'list', home, chat, 'Escape'),
            ('close', 'help', frame('help_120'), home, 'Escape'),
        ):
            with self.subTest(action=action):
                replay = Replay(before, after)
                self.action(replay, action, state)
                self.assertEqual(replay.keys, [key])
        replay = Replay(frame('no_thread_120'))
        with self.assertRaisesRegex(center.Changed, r'does not offer Esc.*Codex 0\.172\.0'):
            self.action(replay, 'back')
        self.assertEqual(replay.keys, [])

    def test_retry_while_still_locked(self):
        locked = frame('thread_locked_120')
        replay = Replay(locked, locked)
        self.action(replay, 'retry', 'locked')
        self.assertEqual(replay.keys, ['r'])

    def test_locked_actions(self):
        chat = frame('chat_after_new_120')
        for action, key, after in (('retry', 'r', chat), ('fork', 'f', chat), ('center', 'Escape', frame('all_120'))):
            with self.subTest(action=action):
                replay = Replay(frame('thread_locked_120'), after)
                self.action(replay, action, 'locked')
                self.assertEqual(replay.keys, [key])

    def test_wrong_state_incomplete_screen_and_wrong_action_send_no_keys(self):
        for screen, state, action, version, text in (
            ('help_120', 'list', 'new', '0.173.0', 'Codex 0.173.0.*checked against Codex 0.172.0'),
            ('narrow_60', 'list', 'new', None, 'this Codex version.*checked against Codex 0.172.0'),
            ('thread_locked_120', 'locked', 'new', '0.172.0', 'does not offer'),
            ('all_120', 'list', 'x', '0.172.0', 'does not offer'),
        ):
            with self.subTest(screen=screen, action=action), patch.object(
                    terminal_input, '_codex_package_version', return_value=None):
                replay = Replay(frame(screen))
                with self.assertRaisesRegex(center.Changed, text):
                    self.action(replay, action, state, entry=dict(ENTRY, agent_version=version))
                self.assertEqual(replay.keys, [])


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

    def test_a_replaced_binary_names_no_version(self):
        with tempfile.TemporaryDirectory() as root, patch.object(terminal_input.procinfo, 'ROOT', str(Path(root, 'proc'))), \
                patch.object(terminal_input, '_package_versions', {}):
            entry = self.entry(root, self.package(root, '0.172.0-linux-x64') + ' (deleted)')
            self.assertIsNone(terminal_input._agent_version(entry))


class VerifyTests(unittest.TestCase):
    """The route proves the process and pane, not a conversation: the command center shows none (B832 live check)."""

    def check(self, *, conversation, pane_root='1', mode='0'):
        entry = dict(ENTRY, owner_pid=1, process_start=5)
        run = Mock(return_value=SimpleNamespace(stdout=f'{pane_root}\tnode\t{mode}\n'))
        with patch.object(terminal_input.detection_rules, 'available', return_value=True), \
                patch.object(terminal_input.procinfo, 'comm', return_value='codex'), \
                patch.object(terminal_input, 'process_start', return_value=5), \
                patch.object(terminal_input, 'verify_codex', side_effect=RuntimeError('title')) as codex:
            terminal_input.verify(entry, run, conversation=conversation)
        return codex

    def test_command_center_skips_only_the_conversation_proof(self):
        self.assertFalse(self.check(conversation=False).called)
        with self.assertRaisesRegex(RuntimeError, 'title'):
            self.check(conversation=True)

    def test_command_center_still_checks_the_pane(self):
        with self.assertRaisesRegex(RuntimeError, 'Return to the agent prompt'):
            self.check(conversation=False, mode='1')  # copy mode


class RouteTests(unittest.TestCase):
    def post(self, *, entry=ENTRY, failure=None, headers=None, denied=False, switch_to=None, **body):
        payload = json.dumps({'session': ENTRY['id'], 'thread': ENTRY['thread'], 'action': 'group',
                              'state': 'list', **body}).encode()
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/command-center'
        handler.rfile = io.BytesIO(payload)
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test', 'X-Codex-Mobile': '1',
                           'Content-Length': str(len(payload)), **(headers or {})}
        handler.respond = Mock()
        handler.deny = Mock(return_value=denied)
        lock = threading.Lock()
        calls = []
        live_entry = entry

        def initial_sessions():
            self.assertFalse(lock.locked())
            return [live_entry]

        @contextmanager
        def send_lock():
            nonlocal live_entry
            if switch_to is not None:
                live_entry = switch_to
            with lock:
                yield

        def verify(config, *, conversation=True):
            self.assertTrue(lock.locked())
            self.assertEqual(config, entry)
            self.assertFalse(conversation)  # a pane on the command center has no conversation to prove
            calls.append('verify')

        def recheck(config, run):
            self.assertTrue(lock.locked())
            self.assertEqual(config, entry)
            calls.append('recheck')
            if isinstance(live_entry, Exception):
                raise live_entry
            return live_entry

        def act(config, supplied):
            self.assertTrue(lock.locked())
            self.assertEqual(config, entry)
            self.assertEqual(supplied, json.loads(payload))
            calls.append('act')
            if failure:
                raise failure

        with patch.object(server, 'current_sessions', initial_sessions), patch.object(server, 'verify', verify), \
                patch.object(server, 'codex_recheck', recheck), \
                patch.object(server, 'SEND_LOCK', send_lock()), patch.object(center, 'act', act):
            handler.do_POST()
        handler.deny.assert_called_once()
        return handler.respond.call_args.args if handler.respond.called else None, calls

    def test_strict_validation(self):
        for body in (
            {'action': []}, {'action': 'x'}, {'state': 'unknown'}, {'session': None}, {'session': '%8\n'},
            {'thread': 'thread\x85'}, {'action': 'filter', 'name': 'Ready\x1b'}, {'name': 'Ready'},
            {'digest': 'z' * 64}, {'digest': None}, {'action': 'open', 'row': []},
            {'action': 'open', 'row': REPLY, 'identity': 'z' * 64},
            {'action': 'open', 'row': REPLY, 'identity': 64},
            {'action': 'open', 'row': REPLY, 'identity': None},
            {'action': 'select', 'row': REPLY, 'identity': None},
            {'action': 'new', 'identity': None, 'folder': None},
            {'action': 'new'}, {'action': 'new', 'folder': []},
            *({'action': 'new', 'folder': folder} for folder in (None, '', '  ', '/srv/work\x85', '/srv/work\ud800')),
            {'action': 'open', 'row': REPLY, 'folder': None},
            {'action': 'select', 'row': dict(REPLY, occurrence=True)},
            {'action': 'select', 'row': dict(REPLY, occurrence=-1)},
            {'action': 'select', 'row': dict(REPLY, section='\x1b')},
            {'action': 'select', 'row': dict(REPLY, name='ready\x00')},
            {'action': 'select', 'row': dict(REPLY, other='x')},
        ):
            with self.subTest(body=body):
                response, calls = self.post(**body)
                self.assertEqual(response[0], 400)
                self.assertEqual(calls, [])

    def test_open_identity_and_new_folder_payloads(self):
        for body in (
            {'action': 'open', 'row': REPLY, 'digest': '0' * 64},
            {'action': 'open', 'row': REPLY, 'digest': '0' * 64, 'identity': None},
            {'action': 'open', 'row': REPLY, 'digest': 'aF' * 32, 'identity': 'aF' * 32},
            {'action': 'new', 'folder': '/srv/work'},
        ):
            with self.subTest(body=body):
                self.assertEqual(self.post(**body), ((200, {'accepted': True}), ['verify', 'act']))

    def test_fork_and_retry_recheck_the_conversation_inside_the_lock(self):
        error = {'error': 'This tab changed conversations. Reload it before you try again.'}
        for action in ('fork', 'retry'):
            with self.subTest(action=action):
                self.assertEqual(self.post(action=action, state='locked', switch_to=dict(ENTRY, thread='other')),
                                 ((409, error), ['verify', 'recheck']))
                self.assertEqual(self.post(action=action, state='locked', switch_to=dict(ENTRY, pending_conversation=True)),
                                 ((409, error), ['verify', 'recheck']))
                # The reviewer's case: the same thread, but only a guess names it.
                unproven = {'error': 'Tether cannot confirm which Codex conversation this tab shows. Use the terminal view.'}
                for live in (dict(ENTRY, codex_binding='guess', codex_unresolved=True), dict(ENTRY, codex_binding='guess'),
                             dict(ENTRY, codex_binding='title', codex_unresolved=True), ENTRY):
                    self.assertEqual(self.post(action=action, state='locked', switch_to=live),
                                     ((409, unproven), ['verify', 'recheck']))
                for failure in (OSError('no /proc'), subprocess.TimeoutExpired('tmux', 5), ValueError('bad pane')):
                    self.assertEqual(self.post(action=action, state='locked', switch_to=failure),
                                     ((409, {'error': 'Tether could not check the Codex conversation. Try again.'}),
                                      ['verify', 'recheck']))
                for binding in ('open', 'title'):
                    self.assertEqual(self.post(action=action, state='locked', switch_to=dict(ENTRY, codex_binding=binding)),
                                     ((200, {'accepted': True}), ['verify', 'recheck', 'act']))

    def test_navigation_does_not_recheck_the_conversation(self):
        for body in ({'action': 'filter', 'name': 'Ready'}, {'action': 'new', 'folder': '/srv/work'}):
            with self.subTest(body=body):
                self.assertEqual(self.post(switch_to=dict(ENTRY, thread='other'), **body),
                                 ((200, {'accepted': True}), ['verify', 'act']))

    def test_auth_origin_header_pane_agent_and_thread(self):
        self.assertEqual(self.post(denied=True), (None, []))
        for headers in ({'Origin': 'http://outside.test'}, {'X-Codex-Mobile': ''}):
            response, calls = self.post(headers=headers)
            self.assertEqual(response[0], 403)
            self.assertEqual(calls, [])
        for options, status in (({'entry': dict(ENTRY, agent='claude')}, 400),
                                ({'thread': 'stale'}, 409), ({'entry': dict(ENTRY, writable=False)}, 503)):
            response, calls = self.post(**options)
            self.assertEqual(response[0], status)
            self.assertEqual(calls, [])

    def test_success_and_changed_mapping(self):
        self.assertEqual(self.post(), ((200, {'accepted': True}), ['verify', 'act']))
        reason = 'The task list changed. Use the terminal view for Codex 0.172.0.'
        self.assertEqual(self.post(failure=center.Changed(reason)), ((409, {'error': reason}), ['verify', 'act']))

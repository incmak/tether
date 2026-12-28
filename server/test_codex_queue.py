"""Codex queued prompt captures and chat payload coverage."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from collections import deque
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import codex_queue
import paths
import prompt_actions
import server
import terminal_input
from own_time import own_time


FIXTURES = Path(__file__).parent / 'fixtures/codex_0.170.0_queue'
PULL_FIXTURES = FIXTURES.with_name('codex_0.172.0_queue')
LONG_ROWS = [
    'This is a long queued follow-up message that should wrap across more than one row in the preview',
    'because the pane is only one hundred columns wide, and it keeps going so that it needs a third',
    'row and then a fourth row to be sure the preview cuts it off with an ellipsis line at the end of',
]
LONG_60 = ('This is a long queued follow-up message that should wrap across more than one row in the preview '
           'because the pane is only one hundred columns wide, and it keeps going so…')
URL = 'https://example.com/some/very/long/path/that/keeps/going/and/going/for/a/while/until/it/is/longe'
HINT = '    shift+← edit last queued message'
WRAPPED = ('second queued message that is long enough to wrap across more than one row in the preview because '
           'the pane is one hundred twenty columns wide')
MULTILINE = 'line one\nline two'
PASTE = ' '.join(f'word{i:03d} alpha beta gamma' for i in range(60))
PASTE_PREVIEW = PASTE.split('word013 alpha', 1)[0] + 'word013 alpha…'
NEAR_EDGE = 'narrow pane words wrap here narrow pane words wrap here'
TAIL = 'tail line'


STEER_HEADER = '• Messages to be submitted after next tool call (press esc to interrupt and send immediately)'
REJECTED_HEADER = '• Messages to be submitted at end of turn'
QUEUED_HEADER = '• Queued follow-up inputs'


def styled_frame(name, fixtures=FIXTURES):
    return (fixtures / (name + '.ansi')).read_text()


def frame(name, fixtures=FIXTURES):
    return prompt_actions.plain(styled_frame(name, fixtures))


def entries(*items, start=0, kind='queued'):
    """Items are (text, partial) or (text, partial, prefix). A partial entry's prefix defaults to its text without the last "…"."""
    result = []
    for index, (text, partial, *prefix) in enumerate(items, start=start):
        item = dict(id=index, text=text, time=None, partial=partial, kind=kind)
        if partial:
            item['prefix'] = prefix[0] if prefix else text.removesuffix('…')
        result.append(item)
    return result


def four(long_text=' '.join(LONG_ROWS) + '…'):
    return entries(('say hi', False), (long_text, True), ('!ls -la', False), ('line one\nline two', False))


class QueueScreenTests(unittest.TestCase):
    def test_captures(self):
        six = four() + entries(('a\n\nb', False), ('see ' + URL + '…', True), start=4)
        many = six + entries(*[(f'extra {i}', False) for i in range(1, 13)], start=6)
        cases = (
            ('queued_four', 100, four()),
            ('queued_four_60col', 60, four(LONG_60)),
            ('queued_blank_url', 100, six),
            ('queued_with_draft', 100, six),
            ('queued_many_40rows', 100, many),
            ('queued_many_20rows', 100, None),
            ('idle_reply_quotes_queue', 100, []),
            ('after_esc', 100, []),
        )
        for name, width, expected in cases:
            with self.subTest(frame=name):
                self.assertEqual(codex_queue.parse(frame(name), width), expected)

    def test_without_width_keeps_rows(self):
        self.assertEqual(codex_queue.parse(frame('queued_four')), four('\n'.join(LONG_ROWS) + '…'))

    def test_captures_with_edit_hint_in_0_172(self):
        short_and_wrapped = entries(('say hi', False), (WRAPPED, False))
        three = short_and_wrapped + entries((MULTILINE, False), start=2)
        cases = (
            ('queued_three', 120, three),
            ('queued_three_60col', 60, three),
            ('queued_two', 120, short_and_wrapped),
            ('queued_paste', 120, entries(('say hi', False), (PASTE_PREVIEW, True))),
            ('working_empty_queue_after_key', 120, []),
        )
        for name, width, expected in cases:
            with self.subTest(frame=name):
                screen = frame(name, PULL_FIXTURES)
                self.assertEqual(codex_queue.parse(screen, width), expected)
                self.assertEqual(codex_queue._parse_with_key(screen, width),
                                 (expected, 'shift+←' if expected else None))

    def test_steer_captures(self):
        long_steer = ('steer C is a long steer message that should wrap across more than one row in the preview because '
                      'the pane is only one hundred columns wide and it keeps going so that it needs a third row and '
                      'then a fourth row to be cut with an ellipsis line')
        steer_and_queued = (entries(('rejected R three', False), kind='steer')
                            + entries(('queued Q two', False), start=1))
        rejected_and_queued = (entries(('rejected R one', False), kind='rejected')
                               + entries(('queued Q two', False), start=1))
        cut = 'rejected R four line one\nline two\nline three…'
        url = 'https://example.com/a/very/long/path/that/keeps/going/and/going/for/a/while/until/it/is/longer/t'
        url_60 = 'https://example.com/a/very/long/path/that/keeps/going/an'
        cases = (
            ('steer_pending', 100, entries(('steer two: make it rhyme', False), kind='steer')),
            ('steer_long_and_queued', 100, entries((long_steer, False), kind='steer')
             + entries(('queued Q one', False), start=1)),
            ('steer_and_queued', 100, steer_and_queued),
            ('steer_and_queued_60col', 60, steer_and_queued),
            ('rejected_and_queued', 100, rejected_and_queued),
            ('rejected_and_queued_60col', 60, rejected_and_queued),
            ('rejected_cut_url', 100, entries((cut, True), ('rejected R five ' + url + '…', True), kind='rejected')),
            ('rejected_cut_url_60col', 60, entries((cut, True), ('rejected R five ' + url_60 + '…', True), kind='rejected')),
            ('rejected_clipped_14rows', 100, None),
            ('queued_after_steers_60col', 60, entries(('queued Q one', False))),
        )
        for name, width, expected in cases:
            with self.subTest(frame=name):
                self.assertEqual(codex_queue.parse(frame(name, PULL_FIXTURES), width), expected)

    def test_words_after_a_clipped_url_keep_the_prefix_at_the_clip(self):
        # Codex clips each wrapped row on its own (wrap_preview_lines), so words after a URL go on in the next rows.
        url = 'https://example.com/a/very/long/path/that/keeps/going/an'
        screen = frame('rejected_cut_url_60col', PULL_FIXTURES).replace(
            '    ' + url + '\n', '    ' + url + '\n    and then fix it\n')
        self.assertEqual(codex_queue.parse(screen, 60)[1:], entries(
            # Only the URL lost characters, so the "…" marks that spot and the text does not end in one.
            ('rejected R five ' + url + '… and then fix it', True, 'rejected R five ' + url),
            start=1, kind='rejected'))

    def test_unknown_rows_and_missing_hint_refuse_the_entire_queue(self):
        screen = frame('queued_four')
        for changed in (
            screen.replace('    line two', '  unexpected content'),
            screen.replace(HINT + '\n', ''),
            frame('queued_many_20rows').replace('  ↳ see\n', '    another line after the blank\n'),
        ):
            with self.subTest(changed=changed.splitlines()[24:34]):
                self.assertIsNone(codex_queue.parse(changed, 100))

    def test_unverified_composer_refuses(self):
        for name in ('queued_four', 'queued_many_20rows'):
            with self.subTest(frame=name):
                screen = frame(name).split('  GPT-6.2-Sol')[0]
                self.assertIsNone(codex_queue.parse(screen, 100))
        screen = frame('after_esc').replace('■ Conversation interrupted', '■ A different event')
        self.assertIsNone(codex_queue.parse(screen, 100))

    def test_edit_binding_can_change_and_one_spacer_also_works(self):
        screen = frame('queued_four').replace(HINT + '\n\n\n', '    alt+← edit last queued message\n\n')
        self.assertEqual(codex_queue.parse(screen, 100), four())

    def test_steer_sections_precede_queue_without_status(self):
        tail = frame('queued_four_60col').split('• Queued follow-up inputs', 1)[1]
        screen = ('• Messages to be submitted after next tool call (press esc\n'
                  '  to interrupt and send immediately)\n'
                  '  ↳ pending steer\n'
                  '    second line\n\n'
                  '• Messages to be submitted at end of turn\n'
                  '  ↳ rejected steer\n\n'
                  '• Queued follow-up inputs' + tail)
        expected_queue = [dict(entry, id=entry['id'] + 2) for entry in four(LONG_60)]
        self.assertEqual(codex_queue.parse(screen, 60),
                         entries(('pending steer\nsecond line', False), kind='steer')
                         + entries(('rejected steer', False), kind='rejected', start=1) + expected_queue)

    def test_all_three_sections_are_complete_with_hint_even_without_status(self):
        screen = frame('steer_and_queued_60col', PULL_FIXTURES)
        screen = screen[screen.index('• Messages to be submitted'):].replace(
            QUEUED_HEADER, REJECTED_HEADER + '\n  ↳ rejected steer\n\n' + QUEUED_HEADER)
        self.assertEqual(codex_queue.parse(screen, 60),
                         entries(('rejected R three', False), kind='steer')
                         + entries(('rejected steer', False), kind='rejected', start=1)
                         + entries(('queued Q two', False), start=2))

    def test_invalid_steer_sections_refuse_the_whole_preview(self):
        screen = frame('steer_and_queued', PULL_FIXTURES)
        for name, changed in (
            ('wrong order', screen.replace(STEER_HEADER, QUEUED_HEADER).replace(
                QUEUED_HEADER + '\n  ↳ queued Q two', STEER_HEADER + '\n  ↳ queued Q two')),
            ('wrong earlier order', screen.replace(STEER_HEADER, REJECTED_HEADER + '\n  ↳ rejected steer\n\n' + STEER_HEADER)),
            ('repeated', screen.replace(QUEUED_HEADER, STEER_HEADER + '\n  ↳ another steer\n\n' + QUEUED_HEADER)),
            ('empty', screen.replace('  ↳ rejected R three\n', '')),
            ('missing separator', screen.replace('\n\n' + QUEUED_HEADER, '\n' + QUEUED_HEADER)),
            ('unknown row', screen.replace('  ↳ rejected R three', '  ↳ rejected R three\nunknown row\n    line two')),
            ('bad header', frame('steer_and_queued_60col', PULL_FIXTURES).replace('  to interrupt', '  to stop')),
        ):
            with self.subTest(case=name):
                self.assertEqual(codex_queue._parse(changed, 100), 'unexpected row')
                self.assertIsNone(codex_queue.parse(changed, 100))

    def test_pending_header_allows_a_different_binding_or_no_binding(self):
        screen = frame('steer_pending', PULL_FIXTURES)
        for suffix in (' (press ctrl+c to interrupt and send immediately)', ''):
            with self.subTest(suffix=suffix):
                changed = screen.replace(' (press esc to interrupt and send immediately)', suffix)
                self.assertEqual(codex_queue.parse(changed, 100),
                                 entries(('steer two: make it rhyme', False), kind='steer'))

    def test_header_without_entries_or_hint(self):
        screen = frame('queued_four')
        block = screen[screen.index('  ↳ say hi'):screen.index(HINT) + len(HINT)]
        self.assertEqual(codex_queue.parse(screen.replace(block + '\n', ''), 100), [])

    def test_misplaced_blank_rows_refuse(self):
        screen = frame('queued_four')
        for row in ('  ↳ say hi', '  ↳ !ls -la', HINT):
            with self.subTest(row=row):
                self.assertIsNone(codex_queue.parse(screen.replace(row, '\n' + row), 100))

    def test_blank_preview_line_before_cut_marker_is_preserved(self):
        screen = frame('queued_four').replace('    ' + LONG_ROWS[2] + '\n', '\n')
        expected = four(' '.join(LONG_ROWS[:2]) + '\n…')
        self.assertEqual(codex_queue.parse(screen, 100), expected)

    def test_wrap_and_clipping_use_display_columns(self):
        screen = frame('queued_four')
        block = screen[screen.index('  ↳ say hi'):screen.index(HINT)]
        body = '  ↳ 0123456789\n    界界界界界\n  ↳ ' + ('界' * 10) + '\n'
        self.assertEqual(codex_queue.parse(screen.replace(block, body), 24),
                         entries(('0123456789 界界界界界', False), ('界' * 10 + '…', True)))

    def test_full_width_wrapped_row_is_not_cut(self):
        # LONG_ROWS[0] fills the 96 columns Codex has at width 100. Codex wraps at spaces, so the text is complete.
        screen = frame('queued_four').replace(
            '    ' + LONG_ROWS[2] + '\n    …\n', '').replace('    ' + LONG_ROWS[1], '    short tail')
        self.assertEqual(len(LONG_ROWS[0]), 96)
        self.assertEqual(codex_queue.parse(screen, 100), four(LONG_ROWS[0] + ' short tail')[:1]
                         + entries((LONG_ROWS[0] + ' short tail', False), start=1)
                         + four()[2:])

    def test_steer_rows_above_the_composer_are_not_a_clipped_queue(self):
        screen = frame('queued_four')
        block = screen[screen.index('• Queued follow-up inputs'):screen.index(HINT) + len(HINT)]
        steer = '• Messages to be submitted at end of turn\n  ↳ rejected steer'
        self.assertEqual(codex_queue._parse_with_key(screen.replace(block, steer), 100),
                         (entries(('rejected steer', False), kind='rejected'), None))

    def test_rejected_rows_above_the_composer_use_the_status_anchor(self):
        screen = frame('queued_four')
        block = screen[screen.index('• Queued follow-up inputs'):screen.index(HINT) + len(HINT)]
        steer = '• Messages to be submitted at end of turn\n  ↳ rejected steer'
        self.assertEqual(codex_queue.parse(screen.replace(block, steer), 100),
                         entries(('rejected steer', False), kind='rejected'))

    def test_steer_without_hint_refuses_missing_or_clipped_status(self):
        screen = frame('steer_pending', PULL_FIXTURES)
        status = next(row for row in screen.splitlines() if 'esc to interrupt' in row)
        for changed in (screen[screen.index(status):], screen.replace(status, '• A reply quotes the preview')):
            with self.subTest(status=changed.splitlines()[0]):
                self.assertEqual(codex_queue._parse(changed, 100), 'clipped')
                self.assertIsNone(codex_queue.parse(changed, 100))

    def test_keeps_the_last_50_entries_with_their_screen_indexes(self):
        screen = frame('queued_four')
        block = screen[screen.index('  ↳ say hi'):screen.index(HINT)]
        body = ''.join(f'  ↳ prompt {i}\n' for i in range(52))
        self.assertEqual(codex_queue.parse(screen.replace(block, body), 100),
                         entries(*[(f'prompt {i}', False) for i in range(2, 52)], start=2))


    def test_keeps_the_last_50_entries_with_their_screen_indexes_across_sections(self):
        screen = frame('queued_four')
        block = screen[screen.index('  ↳ say hi'):screen.index(HINT)]
        steers = STEER_HEADER + '\n  ↳ first\n  ↳ second\n  ↳ third\n\n'
        body = ''.join(f'  ↳ prompt {i}\n' for i in range(49))
        screen = screen.replace(QUEUED_HEADER, steers + QUEUED_HEADER).replace(block, body)
        self.assertEqual(codex_queue.parse(screen, 100), entries(('third', False), start=2, kind='steer')
                         + entries(*[(f'prompt {i}', False) for i in range(49)], start=3))


class PullBackTests(unittest.TestCase):
    def setUp(self):
        self.entry = {'id': '%42', 'agent': 'codex', 'agent_version': '0.172.0', 'thread': 'queue-fixture'}
        self.verify = self.enterContext(patch.object(terminal_input, 'verify'))
        self.package_version = self.enterContext(patch.object(terminal_input, '_codex_package_version',
                                                              return_value='0.172.0+build'))
        self.enterContext(own_time(terminal_input, sleep=Mock()))

    def run_tmux(self, *frames, width=120, cursor=36, probe=None):
        screens = deque(frames)

        def run(argv, **kwargs):
            self.assertEqual(argv[0], paths.TMUX)
            self.assertIn(self.entry['id'], argv)
            if argv[1] == 'capture-pane':
                self.assertIn('-e', argv)
                stdout = screens.popleft()
                if isinstance(stdout, Exception):
                    raise stdout
                if 'tether-width=#{pane_width}' in argv:  # tmux answers the width in the same command
                    stdout += ('' if stdout.endswith('\n') else '\n') + f'tether-width={width}\n'
            elif argv[1] == 'display':
                if argv[-1] == '#{cursor_x} #{cursor_y}':
                    stdout = '{} {}\n'.format(*probe())
                else:
                    stdout = str({'#{pane_width}': width, '#{cursor_y}': cursor}[argv[-1]]) + '\n'
            elif argv[1] == 'send-keys':
                self.assertIn(argv[-1], ('S-Left', 'M-Up', 'Home', 'Left', 'End', 'Right', 'C-e', 'C-u', 'BSpace'))
                if probe is not None and argv[-1] in ('Home', 'Left', 'End', 'Right'):
                    probe(argv[-1])
                stdout = ''
            else:
                self.fail(f'Unexpected tmux command: {argv}')
            return subprocess.CompletedProcess(argv, 0, stdout, '')

        return Mock(side_effect=run)

    def send_keys(self, run):
        return [args[0][-1] for args, _ in run.call_args_list if args[0][1] == 'send-keys']

    def cursor_model(self, start, rows, logical_starts, *, override=None):
        row_ends = [(2 + terminal_input._terminal_columns(row), start + index) for index, row in enumerate(rows)]
        position = row_ends[-1]
        key_count = 0

        def cursor(key=None):
            nonlocal position, key_count
            if key is None:
                return position
            _, y = position
            row = y - start
            logical_start = max(index for index in logical_starts if index <= row)
            next_start = next((index for index in logical_starts if index > row), len(rows))
            destinations = dict(Home=(2, start + logical_start), Left=row_ends[logical_start - 1],
                                End=row_ends[next_start - 1], Right=(2, start + next_start))
            key_count += 1
            destination = destinations[key]
            position = override(key_count, position, destination) if override else destination

        return cursor

    def synthetic_pull(self, rows, *, preview=None, edit_hint='shift+←'):
        preview = rows if preview is None else preview
        before = (f'• Queued follow-up inputs\n  ↳ {preview[0]}\n'
                  + ''.join(f'    {row}\n' for row in preview[1:])
                  + f'    {edit_hint} edit last queued message\n\n› Ask Codex to do anything\n\n  ? for shortcuts\n')
        start = 4
        after = ('\n' * start + f'› {rows[0]}\n' + ''.join(f'  {row}\n' for row in rows[1:])
                 + '\n  tab to queue message\n')
        empty = '\n' * start + '› Ask Codex to do anything\n\n  ? for shortcuts\n'
        return before, after, empty, start

    def test_recovers_typed_break_and_soft_wrap_from_identical_rows(self):
        # 'a ' * 58 + 'z' fills the composer row (117 of 120): short words at the break still mean a wrap at a space.
        for width, upper in ((60, NEAR_EDGE), (120, 'a ' * 56 + 'xx'), (120, 'a ' * 58 + 'z')):
            for starts, separator in (((0, 1), '\n'), ((0,), ' ')):
                with self.subTest(width=width, separator=separator):
                    rows = [upper, TAIL]
                    before, after, empty, start = self.synthetic_pull(rows)
                    keys = ['Home', 'Left', 'Home', 'End', 'Right', 'End'] if separator == '\n' else ['Home', 'End']
                    cursor = self.cursor_model(start, rows, starts)
                    run = self.run_tmux(before, *([after] * (len(keys) + 2)), empty,
                                        width=width, probe=cursor)
                    expect = upper + ' ' + TAIL
                    self.assertEqual(codex_queue.pull_back(self.entry, expect, 1, run, Mock()),
                                     upper + separator + TAIL)
                    self.assertEqual(self.send_keys(run), ['S-Left', *keys, 'C-e', 'C-u'])

    def test_a_shell_command_comes_back_with_its_marker(self):
        # Codex draws the "!" as the marker (B1287). These are the real screens of one pull-back during a turn: C-u
        # leaves an empty shell box, so one more key leaves shell mode.
        def screen(name):
            return (FIXTURES.parent / 'codex_0.177.3_shell_mode' / f'{name}_120col.ansi').read_text(encoding='utf-8')

        pulled = screen('shell_pulled_busy')
        run = self.run_tmux(screen('queued'), pulled, pulled, screen('shell_empty_busy'), screen('pulled_empty'))
        self.assertEqual(codex_queue.pull_back(self.entry, '!echo queued-one', 1, run, Mock()), '!echo queued-one')
        self.assertEqual(self.send_keys(run), ['S-Left', 'C-e', 'C-u', 'BSpace'])
        # The row checks count columns, so a longer command stays in the box.
        run = self.run_tmux(screen('queued_two_lines'), screen('shell_pulled_two_lines_busy'))
        with self.assertRaises(terminal_input.DraftKept):
            codex_queue.pull_back(self.entry, '!echo a\necho b', 1, run, Mock())
        self.assertEqual(self.send_keys(run), ['S-Left'])

    def test_checks_each_key_and_restores_a_draft_with_mixed_breaks(self):
        rows = [NEAR_EDGE, TAIL, 'last line']
        before, after, empty, start = self.synthetic_pull(rows)
        keys = ['Home', 'Left', 'Home', 'End', 'Right', 'End']
        cursor = self.cursor_model(start, rows, (0, 2))
        run = self.run_tmux(before, *([after] * (len(keys) + 2)), empty, width=60, probe=cursor)
        expect = NEAR_EDGE + ' ' + TAIL + '\nlast line'
        self.assertEqual(codex_queue.pull_back(dict(self.entry, agent_version='0.173.0'),
                                               expect, 1, run, Mock()), expect)
        self.assertEqual(self.send_keys(run), ['S-Left', *keys, 'C-e', 'C-u'])
        self.assertEqual(cursor(), (11, start + 2))
        commands = [args[0] for args, _ in run.call_args_list]
        for index, command in enumerate(commands):
            if command[1] == 'send-keys' and command[-1] in keys:
                self.assertEqual(commands[index - 2][1:3], ['capture-pane', '-e'])
                self.assertEqual(commands[index - 1][-1], '#{cursor_x} #{cursor_y}')

    def test_keeps_draft_if_cursor_motion_disagrees_with_the_probe(self):
        rows = [NEAR_EDGE, TAIL]
        before, after, _, start = self.synthetic_pull(rows)
        cases = (
            ('no movement', 1, lambda before, _: before, ['Home']),
            ('Home lands below the draft', 1, lambda _, after: (2, after[1] + 1), ['Home']),
            ('Left misses the previous line end', 2, lambda _, after: (after[0] - 1, after[1]), ['Home', 'Left']),
            ('final End misses the end', 6, lambda _, after: (after[0] - 1, after[1]),
             ['Home', 'Left', 'Home', 'End', 'Right', 'End']),
        )
        for name, key_number, wrong_move, keys in cases:
            with self.subTest(name=name):
                def override(number, current, destination):
                    return wrong_move(current, destination) if number == key_number else destination

                cursor = self.cursor_model(start, rows, (0, 1), override=override)
                run = self.run_tmux(before, *([after] * (len(keys) + 1)), width=60, probe=cursor)
                sleep = Mock()
                with self.assertRaises(terminal_input.DraftKept):
                    codex_queue.pull_back(self.entry, NEAR_EDGE + ' ' + TAIL, 1, run, sleep)
                self.assertEqual(self.send_keys(run), ['S-Left', *keys])
                if name == 'no movement':
                    self.assertEqual(sleep.call_args_list, [call(.15)] + [call(.03)] * 20)

    def test_keeps_draft_if_the_screen_changes_between_probe_keys(self):
        rows = [NEAR_EDGE, TAIL]
        before, after, _, start = self.synthetic_pull(rows)
        approval = 'Would you like to run the following command?\n\n  1. Yes, proceed\n  2. No, cancel\n'
        screens = (after.replace(TAIL, 'changed line'), '\n' + after, approval + after[start:])
        for changed in screens:
            with self.subTest(screen=changed):
                cursor = self.cursor_model(start, rows, (0, 1))
                run = self.run_tmux(before, after, after, changed, width=60, probe=cursor)
                with self.assertRaises(terminal_input.DraftKept):
                    codex_queue.pull_back(self.entry, NEAR_EDGE + ' ' + TAIL, 1, run, Mock())
                self.assertEqual(self.send_keys(run), ['S-Left', 'Home'])

    def test_keeps_draft_without_probing_a_bare_edit_key_large_draft_or_full_upper_row(self):
        cases = (
            (60, [NEAR_EDGE, TAIL], '←', 'Left'),
            (60, [NEAR_EDGE] * 31, 'shift+←', 'S-Left'),
            (120, ['a ' + 'b' * 115, 'bbb'], 'shift+←', 'S-Left'),  # a word longer than the row may be split
        )
        for width, rows, hint, key in cases:
            with self.subTest(width=width, rows=len(rows), hint=hint):
                # Keep the preview within its three-row limit so the composer can reach the draft size check.
                preview = rows if len(rows) <= 3 else [' '.join(rows)]
                before, after, _, _ = self.synthetic_pull(rows, preview=preview, edit_hint=hint)
                run = self.run_tmux(before, after, width=width)
                with self.assertRaises(terminal_input.DraftKept):
                    codex_queue.pull_back(self.entry, ' '.join(rows), 1, run, Mock())
                self.assertEqual(self.send_keys(run), [key])

    def test_keeps_draft_if_probe_claims_a_wrap_where_the_next_word_fits(self):
        rows = ['short', NEAR_EDGE, TAIL]
        before, after, _, start = self.synthetic_pull(rows)
        cursor = self.cursor_model(start, rows, (0,))
        run = self.run_tmux(before, after, after, after, width=60, probe=cursor)
        with self.assertRaises(terminal_input.DraftKept):
            codex_queue.pull_back(self.entry, 'short\n' + NEAR_EDGE + ' ' + TAIL, 1, run, Mock())
        self.assertEqual(self.send_keys(run), ['S-Left', 'Home', 'End'])
        self.assertEqual(cursor(), (11, start + 2))

    def test_keeps_draft_if_no_home_changes_rows_on_an_unverified_version(self):
        rows = [NEAR_EDGE, TAIL]
        before, after, _, start = self.synthetic_pull(rows)
        cursor = self.cursor_model(start, rows, (0, 1))
        run = self.run_tmux(before, *([after] * 7), width=60, probe=cursor)
        self.package_version.return_value = '0.173.0'
        with self.assertRaisesRegex(terminal_input.DraftKept, r'Codex 0\.173\.0'):
            codex_queue.pull_back(dict(self.entry, agent_version='0.173.0'),
                                  NEAR_EDGE + ' ' + TAIL, 1, run, Mock())
        self.assertEqual(self.send_keys(run), ['S-Left', 'Home', 'Left', 'Home', 'End', 'Right', 'End'])
        self.assertEqual(cursor(), (11, start + 1))

    def test_does_not_trust_home_from_the_version_at_transcript_start(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        transcript = folder / 'resumed.jsonl'
        transcript.write_text('{"type":"session_meta","payload":{"cli_version":"0.172.0"}}\n')
        entry = {key: value for key, value in self.entry.items() if key != 'agent_version'}
        entry['transcript'] = str(transcript)
        self.package_version.return_value = None
        self.assertEqual(terminal_input._agent_version(entry), '0.172.0')
        rows = [NEAR_EDGE, TAIL]
        before, after, _, start = self.synthetic_pull(rows)
        run = self.run_tmux(before, *([after] * 7), width=60, probe=self.cursor_model(start, rows, (0, 1)))
        with self.assertRaises(terminal_input.DraftKept):
            codex_queue.pull_back(entry, NEAR_EDGE + ' ' + TAIL, 1, run, Mock())
        self.assertEqual(self.send_keys(run), ['S-Left', 'Home', 'Left', 'Home', 'End', 'Right', 'End'])

    def test_keeps_draft_when_rows_do_not_prove_the_exact_text(self):
        cases = (
            (['def f():', '    return 1'], None, None),
            (['  title'], None, None),
            (['tab here  two'], ['tabhere  two'], None),
            (['a  |  b', 'c'], ['a |  b', 'c'], None),
            (['line one', 'line two'], None, ('  line two', ' line two')),
            (['line one'], None, ('› line one', '›line one')),
            (['line one ↑', 'line two'], None, None),
            (['line one', 'line two↓'], None, None),
            (['line one↓', 'line two'], None, None),
        )
        for rows, preview, change in cases:
            with self.subTest(rows=rows, preview=preview, change=change):
                before, after, _, _ = self.synthetic_pull(rows, preview=preview)
                if change:
                    after = after.replace(*change)
                expect = codex_queue.parse(before, 120)[-1]['text']
                run = self.run_tmux(before, *([after] * 11))
                with self.assertRaises(terminal_input.DraftKept):
                    codex_queue.pull_back(self.entry, expect, 1, run, Mock())
                self.assertEqual(self.send_keys(run), ['S-Left'])

    def test_soft_wrap_requires_a_space_between_the_boundary_characters(self):
        allowed = [('a', 'b'), ('a', '2'), ('9', 'b'), ('9', '2'),
                   *[(char, 'a') for char in ',.:;'],
                   (')', 'a'), (']', '2'), ('a', '('), ('9', '['), ('"', '!'), ('/', "'")]
        refused = [('-', 'a'), ('/', 'a'), ('!', 'a'), ('?', 'a'), ('汉', '汉'), ('a', 'é')]
        for pair in allowed + refused:
            with self.subTest(pair=pair):
                upper, lower = 'word ' * 22 + pair[0], pair[1] + 'continuation  tail'
                rows = [upper, lower]
                before, after, empty, start = self.synthetic_pull(rows)
                expect = codex_queue.parse(before, 120)[-1]['text']
                run = self.run_tmux(before, *([after] * 4), empty, probe=self.cursor_model(start, rows, (0,)))
                if pair in allowed:
                    self.assertEqual(codex_queue.pull_back(self.entry, expect, 1, run, Mock()), upper + ' ' + lower)
                    self.assertEqual(self.send_keys(run), ['S-Left', 'Home', 'End', 'C-e', 'C-u'])
                else:
                    with self.assertRaises(terminal_input.DraftKept):
                        codex_queue.pull_back(self.entry, expect, 1, run, Mock())
                    self.assertNotIn('C-u', self.send_keys(run))

    def test_keeps_long_or_scrolled_draft_before_clear(self):
        rows = ['- item'] * 45
        for shown, preview in ((rows, [' '.join(rows)]), (rows, rows[:3] + ['…']),
                               (['- item ↑', *rows[-29:]], rows[:3] + ['…'])):
            with self.subTest(visible=len(shown), preview=len(preview)):
                before, after, _, _ = self.synthetic_pull(shown, preview=preview)
                expect = codex_queue.parse(before, 120)[-1]['text']
                run = self.run_tmux(before, *([after] * 4), cursor=3 + len(shown))
                with self.assertRaises(terminal_input.DraftKept):
                    codex_queue.pull_back(self.entry, expect, 1, run, Mock())
                self.assertEqual(self.send_keys(run), ['S-Left'])

    def test_keeps_draft_when_request_budget_expires(self):
        for rows, width, expiry_key, expected_keys in (
                (['simple draft'], 120, 'S-Left', ['S-Left']),
                ([NEAR_EDGE, TAIL], 60, 'Home', ['S-Left', 'Home']),
                ([NEAR_EDGE, TAIL], 60, 'End', ['S-Left', 'Home', 'End'])):
            with self.subTest(expiry_key=expiry_key):
                before, after, _, start = self.synthetic_pull(rows)
                run = self.run_tmux(before, *([after] * 5), width=width, probe=self.cursor_model(start, rows, (0,)))

                def clock():
                    expired = expiry_key is None or expiry_key in self.send_keys(run)
                    return 104.01 if expired else 104.0

                expect = codex_queue.parse(before, width)[-1]['text']
                with self.assertRaises(terminal_input.DraftKept):
                    codex_queue.pull_back(self.entry, expect, 1, run, Mock(), started=100.0, clock=clock)
                self.assertEqual(self.send_keys(run), expected_keys)

    def test_refuses_before_the_edit_key_when_the_budget_already_expired(self):
        # A long wait for the send lock: the page gives up at 10 s, so nothing may move after 4 s.
        before, after, _, _ = self.synthetic_pull(['simple draft'])
        run = self.run_tmux(before, after, width=120)
        with self.assertRaisesRegex(RuntimeError, 'waited too long'):
            codex_queue.pull_back(self.entry, 'simple draft', 1, run, Mock(), started=100.0, clock=lambda: 104.01)
        self.assertEqual(self.send_keys(run), [])

    def test_probes_unambiguous_breaks_and_keeps_a_space_run_read_as_a_typed_break(self):
        # "short" + "next" looks like a typed break (the next word fits), but spaces hanging past the edge can make it
        # a wrap. The probe decides; a wrap where the rule saw a typed break is a contradiction, so the text stays.
        rows = ['short', 'next']
        before, after, _, start = self.synthetic_pull(rows)
        run = self.run_tmux(before, *([after] * 6), width=60, probe=self.cursor_model(start, rows, (0,)))
        with self.assertRaises(terminal_input.DraftKept):
            codex_queue.pull_back(self.entry, 'short\nnext', 1, run, Mock())
        self.assertEqual(self.send_keys(run), ['S-Left', 'Home', 'End'])

    def test_quote_allows_a_space_only_next_to_ascii(self):
        self.assertTrue(codex_queue._wrap_requires_space('say "', 'hi'))
        self.assertTrue(codex_queue._wrap_requires_space('word', '"x'))
        self.assertFalse(codex_queue._wrap_requires_space('say "', '汉字'))
        self.assertFalse(codex_queue._wrap_requires_space('汉', '"x'))

    def test_returns_verified_text_when_clear_is_interrupted(self):
        before, after, _, start = self.synthetic_pull(['say hi'])
        approval = 'Would you like to run the following command?\n\n  1. Yes, proceed\n  2. No, cancel\n'
        for failure in (approval + after[start:], terminal_input.DraftChanged(), terminal_input.DraftError(),
                        OSError(), subprocess.TimeoutExpired('tmux capture-pane', 5), ValueError()):
            with self.subTest(failure=type(failure).__name__):
                run = self.run_tmux(before, after, after, failure)
                with self.assertRaisesRegex(codex_queue.ClearIncomplete, 'message may go twice') as caught:
                    codex_queue.pull_back(self.entry, 'say hi', 1, run, Mock())
                self.assertEqual(caught.exception.text, 'say hi')
                self.assertEqual(self.send_keys(run), ['S-Left', 'C-e', 'C-u'])

    def test_edit_key_only_accepts_arrows_and_distinct_modifiers(self):
        cases = {'shift+←': 'S-Left', 'alt+↑': 'M-Up', 'ctrl+shift+→': 'C-S-Right',
                 'shift+ctrl+→': 'S-C-Right', '↓': 'Down', 'shift+x': None, '⌥+↑': None,
                 'f2': None, '': None, 'shift+shift+←': None, 'ctrl++↓': None}
        for hint, key in cases.items():
            with self.subTest(hint=hint):
                self.assertEqual(codex_queue.edit_key(hint), key)

    def test_recovers_multiline_and_wrapped_text_and_clears_draft(self):
        captures = (
            ('queued_three_60col', 'after_pull_multiline_60col', 60, 3, MULTILINE, MULTILINE, (0, 1)),
            ('queued_two', 'after_pull_wrapped', 120, 2, WRAPPED, WRAPPED, (0,)),
        )
        # Every draft of two or more rows is probed, typed breaks too.
        for before, after, width, count, expect, recovered, starts in captures:
            with self.subTest(frame=before):
                self.verify.reset_mock()
                queued = styled_frame(before, PULL_FIXTURES)
                draft = styled_frame(after, PULL_FIXTURES)
                empty = styled_frame('working_empty_queue_after_key', PULL_FIXTURES)
                lines = frame(after, PULL_FIXTURES).splitlines()
                first = max(i for i, line in enumerate(lines) if line.startswith('› '))  # the composer, not history
                rows = [line[2:] for line in lines[first:first + 2]]
                cursor = self.cursor_model(first, rows, starts)
                keys = ['Home', 'End'] if starts == (0,) else ['Home', 'Left', 'Home', 'End', 'Right', 'End']
                run = self.run_tmux(queued, queued, draft, *([draft] * len(keys)), draft, empty,
                                    width=width, probe=cursor)
                sleep = Mock()
                self.assertEqual(codex_queue.pull_back(self.entry, expect, count, run, sleep), recovered)
                self.assertEqual(self.send_keys(run), ['S-Left', *keys, 'C-e', 'C-u'])
                self.assertEqual(sleep.call_args_list, [call(.15)] * 2 + [call(.03)] * len(keys))
                self.assertEqual(self.verify.call_args_list,
                                 [call(self.entry, run, leave_copy_mode=True), call(self.entry, run)])

    def test_keeps_partial_paste_after_the_composer_shows_it_without_clearing(self):
        # The "cancelled" message needs proof that the entry left the queue: the composer must show text first.
        queued = styled_frame('queued_paste', PULL_FIXTURES)
        pasted = styled_frame('after_pull_paste', PULL_FIXTURES)
        run = self.run_tmux(queued, pasted)
        sleep = Mock()
        with self.assertRaisesRegex(terminal_input.DraftKept, 'queue preview shows in full'):
            codex_queue.pull_back(self.entry, PASTE_PREVIEW, 2, run, sleep)
        self.assertEqual(sleep.call_args_list, [call(.15)])
        self.assertEqual(self.send_keys(run), ['S-Left'])

    def test_keeps_a_queued_entry_with_a_clipped_token(self):
        token = 'https://example.com/' + 'a' * 36
        before, after, _, _ = self.synthetic_pull(
            ['see', token + 'b', 'tail'], preview=['see', token, 'tail'])
        expect = 'see ' + token + '… tail'
        self.assertEqual(codex_queue.parse(before, 60), entries((expect, True, 'see ' + token)))
        run = self.run_tmux(before, after, width=60)
        with self.assertRaisesRegex(terminal_input.DraftKept, 'queue preview shows in full'):
            codex_queue.pull_back(self.entry, expect, 1, run, Mock())
        self.assertEqual(self.send_keys(run), ['S-Left'])

    def test_binds_pull_back_to_the_last_queued_entry_and_queued_count(self):
        before, after, empty, _ = self.synthetic_pull(['last queued'])
        for header, steer in ((STEER_HEADER, 'pending steer'), (REJECTED_HEADER, 'rejected steer')):
            screen = before.replace(
                QUEUED_HEADER, f'{header}\n  ↳ {steer}\n\n{QUEUED_HEADER}\n  ↳ first queued')
            for expect, count in (('last queued', 3), ('first queued', 2), (steer, 2)):
                with self.subTest(steer=steer, expect=expect, count=count):
                    run = self.run_tmux(screen)
                    with self.assertRaisesRegex(RuntimeError, 'The Codex queue changed'):
                        codex_queue.pull_back(self.entry, expect, count, run, Mock())
                    self.assertEqual(self.send_keys(run), [])
            with self.subTest(steer=steer):
                run = self.run_tmux(screen, after, after, empty)
                self.assertEqual(codex_queue.pull_back(self.entry, 'last queued', 2, run, Mock()), 'last queued')
                self.assertEqual(self.send_keys(run), ['S-Left', 'C-e', 'C-u'])

    def test_uses_a_remapped_edit_key(self):
        queued = styled_frame('queued_two', PULL_FIXTURES).replace('shift+←', 'alt+↑')
        draft = styled_frame('after_pull_wrapped', PULL_FIXTURES)
        empty = styled_frame('working_empty_queue_after_key', PULL_FIXTURES)
        rows = [row[2:] for row in frame('after_pull_wrapped', PULL_FIXTURES).splitlines()[35:37]]
        cursor = self.cursor_model(35, rows, (0,))
        run = self.run_tmux(queued, draft, draft, draft, draft, empty, probe=cursor)
        self.assertEqual(codex_queue.pull_back(self.entry, WRAPPED, 2, run, Mock()), WRAPPED)
        self.assertEqual(self.send_keys(run), ['M-Up', 'Home', 'End', 'C-e', 'C-u'])

    def test_invalid_request_is_rejected_before_touching_the_pane(self):
        for agent, expect, count in (('claude', 'say hi', 1), ('codex', None, 1), ('codex', '', 1),
                                     ('codex', 'say hi', None), ('codex', 'say hi', 0), ('codex', 'say hi', True),
                                     ('codex', 'say hi', 1.0)):
            with self.subTest(agent=agent, expect=expect, count=count):
                run = Mock()
                with self.assertRaises(ValueError):
                    codex_queue.pull_back(dict(self.entry, agent=agent), expect, count, run, Mock())
                run.assert_not_called()
                self.verify.assert_not_called()

    def test_refuses_unverified_or_stale_queue_before_sending_keys(self):
        queued = styled_frame('queued_two', PULL_FIXTURES)
        with_draft = styled_frame('queued_with_draft', PULL_FIXTURES)
        approval = '\nWould you like to run the following command?\n\n› 1. Yes, proceed\n  2. No, cancel\n'
        cases = (
            (with_draft, 'say hi', 1, terminal_input.DraftError, 'because Codex replaces the draft'),
            (with_draft.replace('my draft', 'Ask Codex to do anything'), 'say hi', 1,
             terminal_input.DraftError, 'unsent draft'),
            (styled_frame('working_empty_queue_after_key', PULL_FIXTURES), 'say hi', 1, RuntimeError,
             'Nothing is queued'),
            (styled_frame('steer_pending', PULL_FIXTURES), 'steer two: make it rhyme', 1, RuntimeError,
             'Nothing is queued'),
            (queued, 'say hi', 2, RuntimeError, 'The Codex queue changed'),
            (queued, WRAPPED, 1, RuntimeError, 'The Codex queue changed'),
            (styled_frame('queued_many_20rows'), 'say hi', 1, RuntimeError, r'Codex 0\.172\.0 .*\(clipped\)'),
            (queued.replace('shift+←', 'shift+x'), WRAPPED, 2, RuntimeError,
             r'Codex 0\.172\.0 .*editing queued messages \(shift\+x\)'),
            (queued + approval, WRAPPED, 2, RuntimeError, 'Respond to the pending approval'),
            (queued.replace('for shortcuts', 'unknown footer'), WRAPPED, 2, RuntimeError,
             r'Codex 0\.172\.0 .*\(unverified composer\)'),
        )
        for screen, expect, count, error, message in cases:
            with self.subTest(message=message):
                run = self.run_tmux(screen)
                with self.assertRaisesRegex(error, message):
                    codex_queue.pull_back(self.entry, expect, count, run, Mock())
                self.assertEqual(self.send_keys(run), [])

    def test_keeps_draft_when_text_cannot_be_confirmed(self):
        queued = styled_frame('queued_three_60col', PULL_FIXTURES)
        draft = styled_frame('after_pull_multiline_60col', PULL_FIXTURES)
        run = self.run_tmux(queued, draft.replace('  line two', '  different'), width=60)
        with self.assertRaisesRegex(terminal_input.DraftKept, r'could not copy it exactly.*Codex 0\.172\.0'):
            codex_queue.pull_back(self.entry, MULTILINE, 3, run, Mock())
        self.assertEqual(self.send_keys(run), ['S-Left'])

    def test_keeps_attachment_placeholders_even_if_the_preview_matches(self):
        for placeholder in ('[Pasted Content 1499 chars]', '[Image #1]'):
            with self.subTest(placeholder=placeholder):
                queued = styled_frame('queued_with_draft', PULL_FIXTURES).replace('say hi', placeholder)
                before = queued.replace('my draft', '\x1b[2mAsk Codex to do anything\x1b[0m')
                draft = queued.replace('my draft', placeholder)
                run = self.run_tmux(before, draft)
                with self.assertRaises(terminal_input.DraftKept):
                    codex_queue.pull_back(self.entry, placeholder, 1, run, Mock())
                self.assertEqual(self.send_keys(run), ['S-Left'])

    def test_keeps_draft_if_it_changes_before_clear(self):
        queued = styled_frame('queued_three_60col', PULL_FIXTURES)
        draft = styled_frame('after_pull_multiline_60col', PULL_FIXTURES)
        for replacement in ('  line three', '    line two'):
            with self.subTest(replacement=replacement):
                run = self.run_tmux(queued, draft, draft.replace('  line two', replacement), width=60)
                with self.assertRaises(terminal_input.DraftKept):
                    codex_queue.pull_back(self.entry, MULTILINE, 3, run, Mock())
                self.assertEqual(self.send_keys(run), ['S-Left'])

    def test_stops_polling_after_ten_reads_of_an_empty_or_unreadable_composer(self):
        queued, draft, empty, _ = self.synthetic_pull(['before', '', 'after'])
        for screen in (empty, draft):
            with self.subTest(screen=screen):
                run = self.run_tmux(queued, *([screen] * 10))
                sleep = Mock()
                with self.assertRaisesRegex(RuntimeError, 'The queued text may be in Codex’s input box; '
                                            'check the terminal'):
                    codex_queue.pull_back(self.entry, 'before\n\nafter', 1, run, sleep)
                self.assertEqual(sleep.call_args_list, [call(.15)] * 10)
                self.assertEqual(self.send_keys(run), ['S-Left'])


class QueuePayloadTests(unittest.TestCase):
    def setUp(self):
        self.entry = {'id': '%42', 'agent': 'codex', 'agent_version': '0.170.0', 'thread': 'queue-fixture'}
        self.screen = frame('queued_four')
        self.state = 'Idle'
        self.status = self.enterContext(patch.object(server, 'live_status', side_effect=self.live_status))
        self.enterContext(patch.object(server, 'snapshot', side_effect=lambda _: {'messages': []}))
        self.enterContext(patch.object(server.shell_log, 'merge', side_effect=lambda _, messages: messages))
        self.enterContext(patch.object(server.continuations, '_read', return_value=None))
        self.enterContext(patch.object(codex_queue, '_refusals', set()))
        self.tmux = self.enterContext(patch.object(codex_queue.subprocess, 'run'))
        self.tmux.return_value.stdout = '100\n'

    def live_status(self, entry, *, on_screen=None):
        if on_screen is not None:
            on_screen(self.screen)
        return {'state': self.state, 'approval': None}

    def test_parse_and_for_chat_omit_raw_preview_rows(self):
        screen = frame('steer_and_queued', PULL_FIXTURES).replace(
            '  ↳ rejected R three\n', '  ↳ rejected R three\n    second line\n')
        expected = (entries(('rejected R three\nsecond line', False), kind='steer')
                    + entries(('queued Q two', False), start=1))
        self.assertEqual(codex_queue.parse(screen, 100), expected)
        self.assertEqual(codex_queue.for_chat(self.entry, screen), expected)
        self.assertEqual(codex_queue._parse_with_key(screen, 100, include_rows=True), (
            [dict(expected[0], rows=['rejected R three', 'second line']), dict(expected[1], rows=['queued Q two'])],
            'shift+←'))

    def test_payload_uses_live_status_screen_in_any_state_and_keeps_queue_with_continuation(self):
        link = dict(id='fixture', history='fixture', target='codex-plan', native=False, at=0)
        for state in ('Idle', 'Working'):
            with self.subTest(state=state), \
                    patch.object(server.continuations, '_read', return_value=link), \
                    patch.object(server.continuations, '_history', return_value=[]):
                self.state = state
                payload = server.chat_payload(self.entry)
                self.assertEqual(payload['queued'], four())
                self.assertEqual(payload['state'], state)
                self.assertEqual(payload['messages'][0]['id'], 'continuation:fixture')
                self.status.assert_called_once()
                self.tmux.assert_called_once_with(
                    [paths.TMUX, 'display', '-p', '-t', '%42', '#{pane_width}'],
                    check=True, capture_output=True, text=True, timeout=5,
                )
                self.status.reset_mock()
                self.tmux.reset_mock()

    def test_refusal_hides_queue_and_logs_once_per_version_and_reason(self):
        self.screen = frame('queued_many_20rows')
        output = StringIO()
        with redirect_stderr(output):
            for _ in range(2):
                self.assertIsNone(server.chat_payload(self.entry)['queued'])
            self.assertIsNone(server.chat_payload(dict(self.entry, agent_version='0.171.0'))['queued'])
            self.screen = frame('queued_four').replace('    line two', '  unexpected content')
            self.assertIsNone(server.chat_payload(self.entry)['queued'])
        self.assertEqual(output.getvalue().splitlines(), [
            'Codex 0.170.0 queue block did not match (clipped); queued prompts hidden',
            'Codex 0.171.0 queue block did not match (clipped); queued prompts hidden',
            'Codex 0.170.0 queue block did not match (unexpected row); queued prompts hidden',
        ])

    def test_steer_only_payload_reads_pane_width(self):
        screen = frame('steer_pending', PULL_FIXTURES)
        wrapped = screen.replace(STEER_HEADER, '• Messages to be submitted after\n'
                                 '  next tool call (press esc to\n  interrupt and send immediately)')
        for width, visible in ((100, screen), (36, wrapped)):
            with self.subTest(width=width):
                self.screen = visible
                self.tmux.return_value.stdout = f'{width}\n'
                self.assertEqual(server.chat_payload(self.entry)['queued'],
                                 entries(('steer two: make it rhyme', False), kind='steer'))
                self.tmux.assert_called_once_with(
                    [paths.TMUX, 'display', '-p', '-t', '%42', '#{pane_width}'],
                    check=True, capture_output=True, text=True, timeout=5,
                )
                self.tmux.reset_mock()

    def test_no_title_skips_tmux_and_shell_mode_skips_queue(self):
        self.screen = frame('after_esc')
        self.assertEqual(server.chat_payload(self.entry)['queued'], [])
        self.screen = frame('queued_four')
        self.assertNotIn('queued', server.chat_payload(self.entry, shell_mode=True))
        self.status.assert_called_with(self.entry)
        self.tmux.assert_not_called()

    def test_width_error_preserves_the_visible_rows(self):
        self.tmux.side_effect = subprocess.TimeoutExpired('tmux display', 5)
        self.assertEqual(server.chat_payload(self.entry)['queued'], four('\n'.join(LONG_ROWS) + '…'))
        self.tmux.assert_called_once()

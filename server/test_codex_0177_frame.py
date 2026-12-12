"""Codex 0.177.3 frames its composer with rules in tmux (B1323). Real captures: fixtures/codex_0.177.3_composer/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import re
import subprocess
import unittest
from unittest.mock import patch

from own_time import own_time

import choice_state
import codex_queue
import footer
import model_picker
import terminal_input
import terminal_replies

FIXTURES = Path(__file__).with_name('fixtures') / 'codex_0.177.3_composer'
APPROVAL = FIXTURES.with_name('codex_0.177.3_approval')
TRUST = FIXTURES.with_name('codex_0.177.3_trust')
FOLDER = '~/work/sample-wt/x9999-codex-0177-screen'
IDLE = ('idle-120', 'idle-60', 'working-120', 'working-draft-120', 'queued-120',
        'canary-composer-120', 'canary-composer-60')


def load(name):
    styled = (FIXTURES / f'{name}.ansi').read_text(encoding='utf-8').rstrip('\n')
    return styled, terminal_input.ANSI_SGR.sub('', styled)


def prompt_row(lines):
    return max(index for index, row in enumerate(lines) if row.startswith('›'))


def rules(lines):
    return [index for index, row in enumerate(lines) if row.startswith('─')]


class CodexRuledComposerTest(unittest.TestCase):
    def test_composer_verifies_between_rules(self):
        for name in IDLE:
            with self.subTest(name):
                _, plain = load(name)
                lines = plain.split('\n')
                top, bottom = rules(lines)
                self.assertEqual(terminal_input.codex_composer_row(lines), top + 1)
                self.assertEqual(top + 2, bottom)
                self.assertTrue(terminal_input.codex_composer_ready(plain))

    def test_unframed_blanks_only_the_two_rules(self):
        _, plain = load('idle-120')
        lines = plain.split('\n')
        top, bottom = rules(lines)
        unframed = terminal_input.codex_unframed(lines)
        self.assertEqual([index for index, row in enumerate(lines) if row != unframed[index]], [top, bottom])
        self.assertEqual(unframed[top], '')
        self.assertEqual(unframed[bottom], '')

    def test_draft_ends_at_the_bottom_rule(self):
        # draft3: an indented "────" draft row is content, not the frame. draft-blanks: blank rows are content.
        for name, draft in (('draft3-120', ['hello draft', '────────────────', 'third']),
                            ('draft-blanks-120', ['first', '', 'after blank', '']),
                            ('draft-60', ['first line of a draft that is long enough to wrap in', 'sixty columns', '',
                                          'after blank'])):
            with self.subTest(name):
                styled, plain = load(name)
                lines = plain.split('\n')
                start = prompt_row(lines)
                bottom = rules(lines)[-1]
                for read_only in (False, True):
                    self.assertEqual(terminal_input._codex_draft_end(lines, styled.split('\n'), start,
                                                                     read_only=read_only), bottom)
                rows = [lines[start][1:].strip(), *(row.strip() for row in lines[start + 1:bottom])]
                self.assertEqual(rows, draft)

    def test_model_command_in_slash_menu(self):
        # model_picker.open: "/model" typed, the slash menu above the frame, no hint row.
        for name in ('slash-model-120', 'slash-model-60'):
            with self.subTest(name):
                _, plain = load(name)
                lines = plain.split('\n')
                start = prompt_row(lines)
                self.assertEqual(lines[start][1:].strip(), '/model')
                self.assertTrue(terminal_input.codex_input_box(lines, start, start + 1, slash_menu=True))
                self.assertFalse(terminal_input.codex_input_box(lines, start, start + 1))

    def test_model_menu_is_not_a_composer(self):
        for name in ('model-menu-120', 'model-menu-60'):
            with self.subTest(name):
                _, plain = load(name)
                self.assertIsNone(terminal_input.codex_composer_row(plain.split('\n')))
                self.assertEqual(model_picker.codex_kind(plain), 'models')
                # The list shows a "↓" scroll mark: the card reads the window with its real numbers (B1329).
                card = choice_state.codex_numbered_menu(plain)
                self.assertEqual([option['id'] for option in card['options']], list(range(1, 9)))

    def test_approval_card(self):
        for name, command in (('approval-120', 'touch canary-yes-120.txt'), ('approval-60', 'touch canary-no-60.txt')):
            with self.subTest(name):
                card = terminal_input.approval((APPROVAL / f'{name}.ansi').read_text(encoding='utf-8'), agent='codex')
                self.assertTrue(card['actionable'])
                self.assertEqual([option['text'] for option in card['options']], [
                    'Yes, proceed (y)',
                    f"Yes, and don't ask again for commands that start with `{command}` (p)",
                    'No, and tell Codex what to do differently (esc)'])

    def test_trust_card_is_not_a_composer(self):
        for name in ('trust-120', 'trust-60'):
            with self.subTest(name):
                plain = terminal_input.ANSI_SGR.sub('', (TRUST / f'{name}.ansi').read_text(encoding='utf-8'))
                self.assertIsNone(terminal_input.codex_composer_row(plain.split('\n')))
                self.assertFalse(terminal_input.codex_composer_ready(plain))

    def test_idle_check_reads_the_turn_boundary_above_the_rule(self):
        for name, width in (('idle-120', 120), ('idle-60', 60)):
            with self.subTest(name):
                _, plain = load(name)
                self.assertTrue(terminal_input._idle_status_rows('codex', plain, {FOLDER}, None, None, width))
        _, plain = load('working-120')
        self.assertFalse(terminal_input._idle_status_rows('codex', plain, {FOLDER}, None, None, 120))
        self.assertTrue(terminal_input.codex_screen_working(plain))

    def test_footer_status_after_the_bottom_rule(self):
        for name in ('idle-120', 'idle-60'):
            with self.subTest(name):
                styled, _ = load(name)
                status = footer.codex_screen(styled)
                self.assertEqual((status['model'], status['effort'], status['tier'], status['context']),
                                 ('GPT-6.2-Sol', 'medium', 'fast', {'percent': 3.0}))

    def test_queue_preview_above_the_top_rule(self):
        _, plain = load('queued-120')
        entries, key = codex_queue._parse_with_key(plain, 120)
        self.assertEqual([(entry['kind'], entry['text']) for entry in entries],
                         [('queued', 'After that, reply with the single word QUEUED.')])
        self.assertEqual(key, 'shift+←')
        _, plain = load('working-120')
        self.assertEqual(codex_queue._parse_with_key(plain, 120), ([], None))

    def test_reply_block_leaves_out_the_top_rule(self):
        _, plain = load('idle-120')
        before = plain.split('\n')
        top = rules(before)[0]
        after = before[2:top] + ['', '• NEW REPLY'] + before[top:]
        block = terminal_replies.reply_block('\n'.join(before), '\n'.join(after))
        self.assertEqual([row for row in block if row.strip()], ['• NEW REPLY'])

    def test_refuses_a_frame_that_is_not_exact(self):
        _, plain = load('idle-120')
        lines = plain.split('\n')
        top, bottom = rules(lines)
        variants = {
            'no bottom rule': lines[:bottom] + [''] + lines[bottom + 1:],
            'no top rule': lines[:top] + [''] + lines[top + 1:],
            'shorter bottom rule': lines[:bottom] + [lines[bottom][:-1]] + lines[bottom + 1:],
            'unindented row in the input': lines[:bottom] + ['x'] + lines[bottom:],
        }
        for name, screen in variants.items():
            with self.subTest(name):
                self.assertIsNone(terminal_input.codex_composer_row(screen))
                self.assertIs(terminal_input.codex_unframed(screen, top + 1), screen)
                start = prompt_row(screen)
                self.assertIsNone(terminal_input._codex_draft_end(screen, screen, start, read_only=True))

    def test_write_path_needs_the_footer_or_nothing_after_the_frame(self):
        # The narrow renderer replays (test_fixtures/narrow) end at the closing rule. A row after it is Codex's footer,
        # which must verify before Tether types into the box: otherwise the write path refuses (B1323 round 2).
        styled, plain = load('idle-120')
        rows, bottom = styled.split('\n'), rules(plain.split('\n'))[-1]
        run = lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, '120\n', '')
        for name, screen, verified in (
                ('captured footer', rows, True),
                ('nothing after the frame', rows[:bottom + 1], True),
                ('unknown footer', rows[:bottom + 1] + ['UNKNOWN FOOTER ROW', 'x'], False),
                ('indented unknown footer', rows[:bottom + 1] + ['  something else'], False)):
            captured = '\n'.join(screen) + '\ntether-width=120\n'
            with self.subTest(name), patch.object(terminal_input, 'capture', return_value=captured), \
                    patch.object(terminal_input, 'verify'), patch.object(terminal_input, 'small_pane_reason', return_value=None):
                if verified:
                    draft = terminal_input.prompt_draft({'id': '%1', 'agent': 'codex'}, run)
                    self.assertEqual((list(draft), draft.complete), ([], True))
                else:
                    with self.assertRaises(RuntimeError):
                        terminal_input.prompt_draft({'id': '%1', 'agent': 'codex'}, run)


class FakeTmux:
    """A Codex pane for key paths: display and capture-pane answer from screens, send-keys and paste-buffer record."""

    def __init__(self, screen, width, typed=None):
        self.screen, self.width, self.typed, self.keys, self.pasted = screen, width, typed, [], False

    def __call__(self, command, **kwargs):
        if command[1] == 'send-keys':
            self.keys.append(command[-1])
        elif command[1] == 'paste-buffer':
            self.pasted = True
        elif command[1] == 'display':
            return subprocess.CompletedProcess(command, 0, f'{self.width}\n', '')
        elif command[1] == 'capture-pane':
            screen = self.typed if self.pasted and self.typed is not None else self.screen
            if '-e' not in command:  # tmux keeps the styles only with -e
                screen = terminal_input.ANSI_SGR.sub('', screen)
            if 'tether-width=#{pane_width}' in command:
                screen += f'tether-width={self.width}\n'
            return subprocess.CompletedProcess(command, 0, screen, '')
        return subprocess.CompletedProcess(command, 0, '', '')


def framed_input(name, rows):
    """The styled capture with its input rows (between the two rules) replaced by rows."""
    styled, plain = load(name)
    top, bottom = rules(plain.split('\n'))[-2:]
    lines = styled.split('\n')
    return '\n'.join(lines[:top + 1] + rows + lines[bottom:]) + '\n'


EMPTY_PROMPT = '\x1b[1m\x1b[39m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m'
CODEX = {'id': '%1', 'agent': 'codex', 'agent_version': '0.177.3'}


class CodexFrameReviewTest(unittest.TestCase):
    """Codex review round 1 of 1f3eb5a1 (B1323): one test per finding."""

    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))

    def test_1_queue_pull_back_needs_the_whole_framed_composer_empty(self):
        # A draft that starts with blank rows ends at the closing rule, not at its first blank row.
        screen = framed_input('queued-120', ['\x1b[1m\x1b[39m›\x1b[0m ', '', '  GPT-6.2-Sol medium fast · model-like row'])
        lines = terminal_input.ANSI_SGR.sub('', screen).split('\n')
        start = prompt_row(lines)
        self.assertEqual(terminal_input._codex_composer_end(lines, start), start + 3)
        run = FakeTmux(screen, 120)
        with self.assertRaises(terminal_input.DraftError):
            codex_queue.pull_back(CODEX, 'After that, reply with the single word QUEUED.', 1, run, lambda _: None)
        self.assertEqual(run.keys, [])
        # The captured empty composer still counts as empty.
        styled, plain = load('queued-120')
        lines = plain.split('\n')
        self.assertTrue(codex_queue._composer_empty(CODEX, styled, lines, prompt_row(lines), 120))

    def test_1_queue_pull_back_needs_the_whole_unframed_composer_empty(self):
        # Codex 0.172.0 ends its composer at a blank row: a later row before the footer is draft text after blank rows.
        before = ('• Queued follow-up inputs\n  ↳ hello\n    shift+← edit last queued message\n\n'
                  '› \n\n  GPT-6.2-Sol medium · model-like row\n\n  ? for shortcuts\n')
        run = FakeTmux(before, 120)
        with self.assertRaises(RuntimeError) as raised:
            codex_queue.pull_back(CODEX, 'hello', 1, run, lambda _: None)
        self.assertEqual(run.keys, [])
        self.assertIsInstance(raised.exception, terminal_input.DraftError)

    def test_2_submit_refuses_a_framed_screen_with_an_unknown_footer(self):
        for name in ('idle-60', 'idle-120'):
            styled, plain = load(name)
            lines, bottom = styled.split('\n'), rules(plain.split('\n'))[-1]
            width = 60 if name.endswith('-60') else 120
            screen = '\n'.join(lines[:bottom + 1] + ['  UNKNOWN FOOTER ROW']) + '\n'
            typed = framed_input(name, ['\x1b[1m\x1b[39m›\x1b[0m hello'])
            typed = '\n'.join(typed.split('\n')[:bottom + 1] + ['  UNKNOWN FOOTER ROW']) + '\n'
            run = FakeTmux(screen, width, typed)
            with self.subTest(name), own_time(terminal_input, sleep=lambda _: None):
                with self.assertRaises(RuntimeError):
                    terminal_input.submit(CODEX, 'hello', run)
                self.assertNotIn('Enter', run.keys)

    def test_3_rules_span_the_pane(self):
        for name, width in (('idle-60', 60), ('idle-120', 120), ('queued-120', 120)):
            _, plain = load(name)
            lines = plain.split('\n')
            top, bottom = rules(lines)[-2:]
            start = prompt_row(lines)
            short = list(lines)
            short[top] = short[bottom] = '─'
            with self.subTest(name, case='one-column rules, no measured width'):
                self.assertIsNone(terminal_input.codex_composer_row(short))
            self.assertEqual(terminal_input.codex_composer_row(lines, width), start)
            for case, rule, measured in (('one-column rules', '─', width),
                                         ('rules one column short', '─' * (width - 1), width),
                                         ('pane one column wider', '─' * width, width + 1)):
                short[top] = short[bottom] = rule
                with self.subTest(name, case=case, measured=measured):
                    self.assertIsNone(terminal_input.codex_frame(short, start, measured))
                    self.assertIsNone(terminal_input.codex_composer_row(short, measured))
        # Queue pull-back reads the pane width and refuses short rules before any key.
        styled, plain = load('queued-120')
        top, bottom = rules(plain.split('\n'))[-2:]
        rows = styled.split('\n')
        rows[top] = rows[bottom] = '\x1b[38;5;244m' + '─' * 119
        run = FakeTmux('\n'.join(rows) + '\n', 120)
        with self.assertRaises(RuntimeError):
            codex_queue.pull_back(CODEX, 'After that, reply with the single word QUEUED.', 1, run, lambda _: None)
        self.assertEqual(run.keys, [])

    def test_4_warnings_only_footer_in_the_strict_readers(self):
        for name, draft, model in (('draft3-120', ['hello draft', '────────────────', 'third'], 'GPT-6.2-Sol'),
                                   ('draft-60', None, 'GPT-6.2-Sol')):
            styled, plain = load(name)
            lines = plain.split('\n')
            start = prompt_row(lines)
            with self.subTest(name):
                self.assertEqual(terminal_input.codex_composer_row(lines), start)
                rows = terminal_input._captured_draft(CODEX, None, styled, read_only=True)
                self.assertTrue(any(rows))
                if draft is not None:
                    self.assertEqual(list(rows), draft)
                self.assertEqual(footer.codex_screen(styled)['model'], model)

    def test_5_fixtures_hold_no_private_paths(self):
        private = re.compile(r'tether-wt|\.tether/|b1323|[/]home/|\b\d{8}-\d{6}-(?!00000000)[0-9a-f]{8}\b')
        for folder in (FIXTURES, APPROVAL, TRUST):
            for file in sorted(folder.iterdir()):
                with self.subTest(file.name):
                    self.assertIsNone(private.search(file.read_text(encoding='utf-8')))



def with_rules(styled, rule):
    """The styled capture with both frame rules replaced by rule."""
    plain = terminal_input.ANSI_SGR.sub('', styled)
    top, bottom = rules(plain.split('\n'))[-2:]
    rows = styled.split('\n')
    rows[top] = rows[bottom] = '\x1b[38;5;244m' + rule + '\x1b[0m'
    return '\n'.join(rows)


class TypedSlash(FakeTmux):
    """Shows the typed screen once /model is typed."""

    def __call__(self, command, **kwargs):
        if command[1] == 'send-keys' and command[-1] == '/model':
            self.pasted = True
        return super().__call__(command, **kwargs)


def no_write(run):
    return (run.pasted, run.keys) == (False, [])


class CodexFrameReviewRound2Test(unittest.TestCase):
    """Codex review round 2 of aad99885 (B1323): every write path checks the frame with the pane width of its own
    capture before its first write. Each test asserts no write at all: no paste and no key."""

    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.enterContext(own_time(terminal_input, sleep=lambda _: None))

    def test_1_submit_pastes_nothing_into_a_frame_with_an_unknown_footer(self):
        for name, width in (('idle-60', 60), ('idle-120', 120)):
            styled, plain = load(name)
            bottom = rules(plain.split('\n'))[-1]
            screen = '\n'.join(styled.split('\n')[:bottom + 1] + ['  UNKNOWN FOOTER ROW']) + '\n'
            run = FakeTmux(screen, width)
            with self.subTest(name):
                with self.assertRaises(RuntimeError):
                    terminal_input.submit(CODEX, 'hello', run)
                self.assertTrue(no_write(run), (run.pasted, run.keys))

    def test_2_submit_refuses_a_malformed_frame_before_any_fallback(self):
        for name, width in (('idle-60', 60), ('idle-120', 120)):
            styled, plain = load(name)
            bottom = rules(plain.split('\n'))[-1]
            footerless = '\n'.join(styled.split('\n')[:bottom + 1]) + '\n'
            for case, screen, rule, pane in (
                    ('rules one column short', styled, '─' * (width - 1), width),
                    ('pane one column wider', styled, '─' * width, width + 1),
                    ('footerless, rules one column short', footerless, '─' * (width - 1), width)):
                run = FakeTmux(with_rules(screen, rule) + '\n', pane)
                with self.subTest(name, case=case):
                    with self.assertRaises(RuntimeError) as raised:
                        terminal_input.submit(CODEX, 'hello', run)
                    self.assertNotIsInstance(raised.exception, terminal_input.DraftError)
                    self.assertTrue(no_write(run), (run.pasted, run.keys))
        # The same captures with full-width rules still verify an empty composer.
        for name, width in (('idle-60', 60), ('idle-120', 120)):
            with self.subTest(name, case='full-width rules'):
                draft = terminal_input.empty_prompt(CODEX, FakeTmux(load(name)[0] + '\n', width))
                self.assertEqual((list(draft), draft.complete), ([], True))

    def test_3_model_queue_and_close_bind_the_rules_to_their_own_capture(self):
        # At 60 columns no footer row reaches the pane edge, so only the measured width shows 59-column rules short.
        idle = load('idle-60')[0] + '\n'
        short = with_rules(load('idle-60')[0], '─' * 59) + '\n'
        # Model picker, short rules before /model: no key at all.
        with patch.object(terminal_input, 'live_status', return_value={'state': 'Idle'}):
            run = FakeTmux(short, 60)
            with self.assertRaises(RuntimeError):
                model_picker.open_picker(CODEX, run=run, sleep=lambda _: None)
            self.assertTrue(no_write(run), (run.pasted, run.keys))
            # Short rules on the /model screen itself: no Enter. Full-width rules reach Enter.
            for rule, enter in (('─' * 59, False), ('─' * 60, True)):
                run = TypedSlash(idle, 60, with_rules(load('slash-model-60')[0], rule) + '\n')
                with self.subTest('/model screen', rule=len(rule)):
                    try:
                        model_picker.open_picker(CODEX, run=run, sleep=lambda _: None)
                    except RuntimeError:
                        pass
                    self.assertEqual(run.keys[:1], ['/model'])
                    self.assertEqual('Enter' in run.keys, enter, run.keys)
        # Queue cursor probe: the draft start that Home and the cursor moves rest on.
        draft_screen = framed_input('idle-60', ['\x1b[1m\x1b[39m›\x1b[0m hello draft']).rstrip('\n')
        lines = terminal_input.ANSI_SGR.sub('', draft_screen).split('\n')
        start = prompt_row(lines)
        draft = terminal_input.codex_draft_rows(CODEX, draft_screen, lines, start, raw=True, width=60)
        self.assertEqual(draft, ['hello draft'])
        self.assertEqual(codex_queue._draft_start(CODEX, draft, FakeTmux(draft_screen + '\n', 60)), start)
        run = FakeTmux(with_rules(draft_screen, '─' * 59) + '\n', 60)
        self.assertIsNone(codex_queue._draft_start(CODEX, draft, run))
        self.assertTrue(no_write(run), (run.pasted, run.keys))
        # Close: the draft check reads the width from the same capture and refuses the short rules.
        import tab_tidy
        target = dict(CODEX, title='Codex')
        for screen, refused in ((idle, False), (short, True)):
            run, detail = FakeTmux(screen, 60), {}
            with self.subTest('close', refused=refused):
                captured = tab_tidy._capture_screen(target, run, terminal_input.capture, detail)
                self.assertEqual(detail.get('pane_width'), 60)
                if refused:
                    with self.assertRaises(RuntimeError):
                        tab_tidy._drafts(target, 'idle', captured, run, lambda *a, **k: '', '0.177.3', 60)
                else:
                    self.assertEqual(tab_tidy._drafts(target, 'idle', captured, run, lambda *a, **k: '', '0.177.3', 60),
                                     ('', ''))
                self.assertTrue(no_write(run), (run.pasted, run.keys))

    def test_4_a_blank_only_draft_is_not_empty(self):
        bare = '\x1b[1m\x1b[39m›\x1b[0m '
        for rows in ([bare, '', ''], [bare, '  '], [EMPTY_PROMPT, '']):
            screen = framed_input('queued-120', rows)
            with self.subTest(rows=rows, path='pull-back'):
                run = FakeTmux(screen, 120)
                with self.assertRaises(terminal_input.DraftError):
                    codex_queue.pull_back(CODEX, 'After that, reply with the single word QUEUED.', 1, run, lambda _: None)
                self.assertTrue(no_write(run), (run.pasted, run.keys))
            with self.subTest(rows=rows, path='submit'):
                run = FakeTmux(framed_input('idle-120', rows), 120)
                with self.assertRaises(terminal_input.DraftError):
                    terminal_input.submit(CODEX, 'hello', run)
                self.assertTrue(no_write(run), (run.pasted, run.keys))
        # Codex 0.172.0: extra blank rows between the composer and the footer are a blank-only draft too.
        before = ('• Queued follow-up inputs\n  ↳ hello\n    shift+← edit last queued message\n\n'
                  '› \n\n\n  ? for shortcuts\n')
        run = FakeTmux(before, 120)
        with self.assertRaises(terminal_input.DraftError):
            codex_queue.pull_back(CODEX, 'hello', 1, run, lambda _: None)
        self.assertTrue(no_write(run), (run.pasted, run.keys))
        # The captured empty composers stay empty.
        for name in ('queued-120', 'idle-120'):
            styled, plain = load(name)
            lines = plain.split('\n')
            with self.subTest(name):
                self.assertTrue(codex_queue._composer_empty(CODEX, styled, lines, prompt_row(lines), 120))
                self.assertEqual(list(terminal_input.empty_prompt(CODEX, FakeTmux(styled + '\n', 120))), [])


class NoWidth(FakeTmux):
    """A capture that comes back without the width tmux reports in the same command."""

    def __call__(self, command, **kwargs):
        command = [part for part in command if 'tether-width' not in part]
        return super().__call__(command, **kwargs)


class ClearsOnCtrlU(FakeTmux):
    """Shows the empty composer once Ctrl+U is pressed."""

    def __init__(self, screen, width, cleared):
        super().__init__(screen, width)
        self.cleared = cleared

    def __call__(self, command, **kwargs):
        if command[1] == 'send-keys' and command[-1] == 'C-u':
            self.screen = self.cleared
        return super().__call__(command, **kwargs)


class CodexFrameWidthAndBlankRowsTest(unittest.TestCase):
    """B1323 round 2 follow-up: a Codex frame read for a key or a close needs the width of its own capture, and every
    draft check treats blank-only rows as a draft."""

    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.enterContext(own_time(terminal_input, sleep=lambda _: None))

    def test_pull_back_refuses_a_capture_without_its_width(self):
        run = NoWidth(load('queued-120')[0] + '\n', 120)
        with self.assertRaises(RuntimeError):
            codex_queue.pull_back(CODEX, 'After that, reply with the single word QUEUED.', 1, run, lambda _: None)
        self.assertTrue(no_write(run), (run.pasted, run.keys))

    def test_close_refuses_a_frame_without_a_measured_width(self):
        import tab_tidy
        styled = load('idle-60')[0]
        target = dict(CODEX, title='Codex')
        with self.assertRaises(RuntimeError):
            tab_tidy._drafts(target, 'idle', styled, FakeTmux(styled, 60), lambda *a, **k: '', '0.177.3', None)
        self.assertEqual(tab_tidy._drafts(target, 'idle', styled, FakeTmux(styled, 60), lambda *a, **k: '', '0.177.3', 60),
                         ('', ''))

    def test_captured_blank_only_draft_is_a_draft(self):
        # Live capture: two Ctrl+J newlines in an empty Codex 0.177.3 composer.
        styled, plain = load('draft-blank-only-120')
        lines = plain.split('\n')
        start = prompt_row(lines)
        self.assertEqual(terminal_input.codex_frame_state(lines, start, 120), (start - 1, start + 3))
        self.assertFalse(codex_queue._composer_empty(CODEX, styled, lines, start, 120))
        for name, call in (('empty_prompt', lambda run: terminal_input.empty_prompt(CODEX, run)),
                           ('submit', lambda run: terminal_input.submit(CODEX, 'hello', run)),
                           ('pull-back', lambda run: codex_queue.pull_back(CODEX, 'hello', 1, run, lambda _: None))):
            run = FakeTmux(styled + '\n', 120)
            with self.subTest(name), self.assertRaises(terminal_input.DraftError):
                call(run)
            self.assertTrue(no_write(run), (name, run.pasted, run.keys))

    def test_a_bare_prompt_row_is_a_draft_of_spaces(self):
        # Live 0.177.3: one typed space drops the placeholder and leaves a bare prompt row (round 3 #5). Only the
        # placeholder proves an empty composer: send and pull-back refuse the bare row, and Clear removes it.
        spaces = framed_input('queued-120', ['\x1b[1m\x1b[39m›\x1b[0m'])
        lines = terminal_input.ANSI_SGR.sub('', spaces).split('\n')
        self.assertFalse(codex_queue._composer_empty(CODEX, spaces, lines, prompt_row(lines), 120))
        for name, call in (('empty_prompt', lambda run: terminal_input.empty_prompt(CODEX, run)),
                           ('submit', lambda run: terminal_input.submit(CODEX, 'hello', run)),
                           ('pull-back', lambda run: codex_queue.pull_back(
                               CODEX, 'After that, reply with the single word QUEUED.', 1, run, lambda _: None))):
            run = FakeTmux(spaces, 120)
            with self.subTest(name), self.assertRaises(terminal_input.DraftError):
                call(run)
            self.assertTrue(no_write(run), (name, run.pasted, run.keys))
        run = ClearsOnCtrlU(spaces, 120, load('queued-120')[0] + '\n')
        terminal_input.clear_draft(CODEX, run)
        self.assertEqual(run.keys, ['C-e', 'C-u'])
        # The live capture of one typed space (draft-space-only-120).
        captured = load('draft-space-only-120')[0] + '\n'
        for name, call in (('empty_prompt', lambda run: terminal_input.empty_prompt(CODEX, run)),
                           ('submit', lambda run: terminal_input.submit(CODEX, 'hello', run))):
            run = FakeTmux(captured, 120)
            with self.subTest(name, screen='captured'), self.assertRaises(terminal_input.DraftError):
                call(run)
            self.assertTrue(no_write(run), (name, run.pasted, run.keys))
        run = ClearsOnCtrlU(captured, 120, load('idle-120')[0] + '\n')
        terminal_input.clear_draft(CODEX, run)
        self.assertEqual(run.keys, ['C-e', 'C-u'])

    def test_clear_draft_clears_a_blank_only_draft(self):
        blank = framed_input('idle-120', ['\x1b[1m\x1b[39m›\x1b[0m ', '', ''])
        run = ClearsOnCtrlU(blank, 120, load('idle-120')[0] + '\n')
        terminal_input.clear_draft(CODEX, run)
        self.assertEqual(run.keys, ['C-e', 'C-u'])
        self.assertFalse(run.pasted)


class PasteScreens(FakeTmux):
    """Shows screens[n] after n pastes and counts the pastes."""

    def __init__(self, screens, width):
        super().__init__(screens[0], width)
        self.screens, self.pastes = screens, 0

    def __call__(self, command, **kwargs):
        if command[1] == 'paste-buffer':
            self.pastes += 1
            self.screen = self.screens[min(self.pastes, len(self.screens) - 1)]
        result = super().__call__(command, **kwargs)
        self.pasted = False  # FakeTmux shows typed after a paste; these screens follow the paste count instead
        return result


PROMPT = '\x1b[1m\x1b[39m›\x1b[0m '


class CodexFrameReviewRound3Test(unittest.TestCase):
    """Codex review round 3 of 60406f2f (B1323), findings 1 to 3: a rule of another shape, each later paste of a
    multipart send, and the model picker's empty check and Enter. Each refusal writes nothing."""

    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.enterContext(own_time(terminal_input, sleep=lambda _: None))

    def test_1_a_rule_of_another_shape_refuses_before_any_paste(self):
        for name, width in (('idle-60', 60), ('idle-120', 120)):
            for rule in ('─' * (width - 1) + '┘', '╭' + '─' * (width - 2) + '╮', '━' * width):
                screen = with_rules(load(name)[0], rule) + '\n'
                lines = terminal_input.ANSI_SGR.sub('', screen).split('\n')
                with self.subTest(name, rule=rule[-3:]):
                    self.assertIsNone(terminal_input.codex_frame_state(lines, prompt_row(lines), width))
                    with self.assertRaises(RuntimeError) as raised:
                        terminal_input.empty_prompt(CODEX, FakeTmux(screen, width))
                    self.assertNotIsInstance(raised.exception, terminal_input.DraftError)
                    run = FakeTmux(screen, width)
                    with self.assertRaises(RuntimeError):
                        terminal_input.submit(CODEX, 'hello', run)
                    self.assertTrue(no_write(run), (run.pasted, run.keys))

    def test_2_each_later_paste_needs_a_fresh_frame_and_the_parts_so_far(self):
        image = '/fixture/uploads/8a1502c4-image.png'
        message = f'{image} What is the progress?'
        idle = load('idle-60')[0] + '\n'
        attached = framed_input('idle-60', [PROMPT + '[Image #1]'])
        both = framed_input('idle-60', [PROMPT + '[Image #1] What is the progress?'])
        with patch('uploads.ROOT', Path('/fixture/uploads')):
            for case, after_image, pastes in (
                    ('verified frame and draft', attached, 2),
                    ('rules one column short', with_rules(attached.rstrip('\n'), '─' * 59) + '\n', 1),
                    ('rule of another shape', with_rules(attached.rstrip('\n'), '─' * 59 + '┘') + '\n', 1),
                    ('another draft', framed_input('idle-60', [PROMPT + '[Image #1] other text']), 1),
                    ('no image', idle, 1)):
                run = PasteScreens([idle, after_image, both], 60)
                with self.subTest(case), self.assertRaises(RuntimeError):
                    terminal_input.submit(CODEX, message, run)  # an image placeholder never authorizes Enter
                self.assertEqual((run.pastes, run.keys), (pastes, []), case)

    def test_2_parts_so_far(self):
        image = r'(?<!\S)(/u/[a-z]+\.png)(?=\s|$)'
        shown = terminal_input._codex_parts_shown
        self.assertTrue(shown(['[Image #1]'], ['/u/a.png'], image))
        self.assertTrue(shown(['[Image #1] [Image #2]', 'two words'], ['/u/a.png', ' ', '/u/b.png', ' two words'], image))
        self.assertTrue(shown(['[Pasted Content 1234 chars][Image #1]'], ['long text ', '/u/a.png'], image))
        self.assertFalse(shown([], ['/u/a.png'], image))
        self.assertFalse(shown(['[Image #1] x'], ['/u/a.png'], image))
        self.assertFalse(shown(['[Image #1]'], ['/u/a.png', ' x'], image))
        self.assertFalse(shown(['x'], [' '], image))

    def test_3_model_picker_decides_empty_on_the_capture_that_types(self):
        # empty_prompt passed earlier; the draft appears before the capture that authorizes /model.
        with patch.object(terminal_input, 'live_status', return_value={'state': 'Idle'}), \
                patch.object(terminal_input, 'empty_prompt', return_value=[]):
            for rows in ([PROMPT + 'hello draft'], [PROMPT.rstrip(), ''], [EMPTY_PROMPT, '', '  more']):
                run = FakeTmux(framed_input('idle-60', rows), 60)
                with self.subTest(rows=rows), self.assertRaises(RuntimeError):
                    model_picker.open_picker(CODEX, run=run, sleep=lambda _: None)
                self.assertTrue(no_write(run), (rows, run.pasted, run.keys))
            run = TypedSlash(load('idle-60')[0] + '\n', 60, load('slash-model-60')[0] + '\n')
            try:
                model_picker.open_picker(CODEX, run=run, sleep=lambda _: None)
            except RuntimeError:
                pass  # the fake never opens the picker
            self.assertEqual(run.keys[:2], ['/model', 'Enter'])

    def test_3_model_picker_enter_needs_only_model_between_the_rules(self):
        idle = load('idle-60')[0] + '\n'
        with patch.object(terminal_input, 'live_status', return_value={'state': 'Idle'}):
            for rows in ([PROMPT + '/model', '', '  gpt-6.2 high'], [PROMPT + '/model', '  gpt-6.2'],
                         [PROMPT + '/model', '']):
                run = TypedSlash(idle, 60, framed_input('slash-model-60', rows))
                with self.subTest(rows=rows), self.assertRaises(RuntimeError):
                    model_picker.open_picker(CODEX, run=run, sleep=lambda _: None)
                self.assertEqual(run.keys, ['/model'], rows)


if __name__ == '__main__':
    unittest.main()

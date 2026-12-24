"""Codex 0.177.3: a message of only uploaded pictures (B1631). Real captures: fixtures/codex_0.177.3_picture_draft/."""
import unittest_isolated  # noqa: F401
import base64
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import codex_messages
import injected_prompts
import server
import terminal_input as terminal
import test_codex_unchecked_draft as drafts
import tool_details

FIXTURES = Path(__file__).parent / 'fixtures' / 'codex_0.177.3_picture_draft'
STAMP = '2099-01-01T12:00:00.000Z'
KEY = 'msg_01a2a5c3-f871-7633-88fc-f1d564a6b0e3'


def load(count, width):
    return (FIXTURES / f'pictures_{count}_{width}.ansi').read_text()


def paths(count):
    return ' '.join(str(terminal.uploads.ROOT / f'{number:08x}-image.png') for number in range(count))


def labels(count):
    return ' '.join(f'[Image #{number}]' for number in range(1, count + 1))


def record(count, text=None, *, path='/tmp/codex-clipboard-ab{}Cd.png', **payload):
    content = []
    for number in range(1, count + 1):
        content += [{'type': 'input_text', 'text': f'<image name=[Image #{number}] path="{path.format(number)}">'},
                    {'type': 'input_image', 'detail': 'high',
                     'image_url': 'data:image/png;base64,' + base64.b64encode(b'picture %d' % number).decode()},
                    {'type': 'input_text', 'text': '</image>'}]
    content.append({'type': 'input_text', 'text': labels(count) if text is None else text})
    return {'type': 'response_item', 'timestamp': STAMP,
            'payload': {'type': 'message', 'id': KEY, 'role': 'user', 'content': content, **payload}}


class Pane:
    """Shows screens[n] after n pastes, and the empty box after an Enter that Codex takes.
    `late`: how many reads after each paste still show the screen before it. `swallow`: ignored Enter presses."""

    def __init__(self, screens, width, *, late=0, swallow=0, stamp=None, clients='', on_enter=None, after_enter=None,
                 cursor=None):
        self.screens, self.width, self.late, self.swallow = screens, width, late, swallow
        self.stamp, self.clients, self.on_enter, self.after_enter = stamp, clients, on_enter, after_enter
        self.cursor = cursor  # (column, row) from the capture, for a box that needs it
        self.pastes, self.enters, self.reads, self.pasted = 0, 0, 0, []

    def screen(self):
        if self.enters > self.swallow:
            return self.after_enter or self.screens[0]
        shown = self.pastes
        if shown and self.reads < self.late:
            shown -= 1
        self.reads += 1
        return self.screens[min(shown, len(self.screens) - 1)]

    def run(self, command, **options):
        out = ''
        if command[1] == 'load-buffer':
            self.pasted.append(options['input'].decode())
        elif command[1] == 'paste-buffer':
            self.pastes, self.reads = self.pastes + 1, 0
        elif command[1] == 'send-keys':
            assert command[-1] == 'Enter', command
            self.enters += 1
            if self.on_enter:
                self.on_enter()
        elif command[1] == 'display':
            out = f'{self.width}\n'
        elif command[1] == 'capture-pane':
            out = self.screen()
            if '-e' not in command:
                out = terminal.ANSI_SGR.sub('', out)
            if self.cursor and any('tether-cursor=' in part for part in command):
                out += 'tether-cursor=1,1,{},{}\n'.format(*self.cursor)
            if 'tether-width=#{pane_width}' in command:
                out += f'tether-width={self.width}\n'
        elif command[1] == 'show-options':
            out = '1\n' if self.stamp is None else self.stamp
        elif command[1] == 'list-clients':
            out = self.clients
        return subprocess.CompletedProcess(command, 0, out, '')


class PictureDraftTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.transcript = directory / 'transcript.jsonl'
        self.transcript.write_text('')
        self.entry = {'id': '%2781', 'agent': 'codex', 'agent_version': '0.177.3', 'thread': 'thread-1',
                      'transcript': self.transcript}
        self.enterContext(patch.object(terminal, 'verify'))
        self.enterContext(patch.object(terminal, 'small_pane_reason', return_value=None))
        self.now = 0
        self.enterContext(patch.object(terminal.time, 'sleep', side_effect=self.sleep))
        self.enterContext(patch.object(terminal.time, 'monotonic', side_effect=lambda: self.now))

    def sleep(self, seconds):
        self.now += max(seconds, .001)

    def screens(self, count, width):
        return [load(number, width) for number in range(count + 1)]

    def refuse(self, pane, message):
        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(self.entry, message, pane.run)
        self.assertEqual(pane.enters, 0)

    def test_real_captures_send_with_one_enter(self):
        for count, width in ((1, 120), (2, 120), (1, 36), (3, 36), (6, 36)):
            with self.subTest(count=count, width=width):
                pane = Pane(self.screens(count, width), width)
                terminal.submit(self.entry, paths(count), pane.run)
                self.assertEqual(pane.enters, 1)
                self.assertEqual(pane.pasted, paths(count).split(' '))  # no paste of the space between two paths

    def test_it_waits_for_each_label_before_the_next_paste(self):
        pane = Pane(self.screens(6, 36), 36, late=4)
        terminal.submit(self.entry, paths(6), pane.run)
        self.assertEqual((pane.pastes, pane.enters), (6, 1))

    def test_a_label_that_never_shows_stops_the_pastes(self):
        pane = Pane([load(0, 120), load(0, 120), load(1, 120)], 120)
        self.refuse(pane, paths(2))
        self.assertEqual(pane.pastes, 1)

    def test_a_swallowed_enter_is_pressed_again(self):
        pane = Pane(self.screens(2, 120), 120, swallow=1)
        terminal.submit(self.entry, paths(2), pane.run)
        self.assertEqual(pane.enters, 2)

    def test_other_labels_after_enter_get_no_second_enter(self):
        pane = Pane(self.screens(2, 120), 120, after_enter=load(1, 120))
        with self.assertRaises(terminal.DeliveryUncertain):
            terminal.submit(self.entry, paths(2), pane.run)
        self.assertEqual(pane.enters, 1)

    def test_a_different_number_or_order_of_labels_gets_no_enter(self):
        one, two = load(1, 120), load(2, 120)
        head, box, tail = two.rpartition('\x1b[38;5;6m[Image #1]\x1b[39m \x1b[38;5;6m[Image #2]\x1b[39m')
        self.assertTrue(box)
        swapped = box.replace('#1]', '#0]').replace('#2]', '#1]').replace('#0]', '#2]')
        for case, last in (('one label', one), ('swapped', head + swapped + tail),
                           ('not from 1', head + box.replace('#2]', '#3]').replace('#1]', '#2]') + tail),
                           ('text after', f'{head}{box} x{tail}'), ('text before', f'{head}x {box}{tail}')):
            with self.subTest(case):
                self.refuse(Pane([load(0, 120), one, last], 120), paths(2))
        self.refuse(Pane([load(0, 120), two], 120), paths(1))

    def test_labels_that_change_before_enter_get_no_enter(self):
        one, end = load(1, 120), '[Image #1]\x1b[39m'
        head, label, tail = one.rpartition(end)
        self.assertTrue(label)
        for case, later in (('text', f'{head}{label} x{tail}'), ('number', head + label.replace('#1', '#2') + tail)):
            with self.subTest(case):
                pane = Pane([load(0, 120), one], 120)
                # The wait for the label and the first exact read see the label; the read right before Enter does not.
                pane.screen = lambda pane=pane, later=later: self.read(pane, [one, one, later])
                self.refuse(pane, paths(1))
                self.assertEqual(pane.reads, 3)

    def read(self, pane, frames):
        if not pane.pastes:
            return load(0, 120)
        pane.reads += 1
        return frames[min(pane.reads, len(frames)) - 1]

    def test_pictures_that_never_show_use_one_budget(self):
        for count in (1, 2):
            with self.subTest(count=count):
                start = self.now
                self.refuse(Pane([load(0, 120)] * count + [load(0, 120)], 120), paths(count))
                self.assertLess(self.now - start, terminal.PICTURE_PASTE_BUDGET + 1)

    def test_an_unknown_version_gets_no_enter(self):
        self.entry['agent_version'] = '0.999.0'
        self.refuse(Pane(self.screens(1, 120), 120), paths(1))

    def test_a_label_that_is_not_the_whole_message_gets_no_enter(self):
        for message in ('/tmp/image.png', 'Read the image', f'look {paths(1)}', f'{paths(1)} look',
                        str(terminal.uploads.ROOT / 'notes.txt')):
            with self.subTest(message=message):
                self.refuse(Pane(self.screens(1, 120), 120), message)

    def test_a_key_during_the_paste_or_a_missing_stamp_gets_no_enter(self):
        self.refuse(Pane(self.screens(1, 120), 120, clients='99999999999\n'), paths(1))
        self.refuse(Pane(self.screens(1, 120), 120, stamp=''), paths(1))

    def startup(self, version, name, width):
        return (FIXTURES.parent / f'codex_{version}_startup' / f'{name}-{width}.ansi').read_text()

    def test_the_startup_box_is_told_from_the_live_box(self):
        for version, name, width in (('0.177.3', 'empty', 120), ('0.180.0', 'empty-filled', 60)):
            self.entry['agent_version'] = version
            draft = terminal.prompt_draft(self.entry, Pane([self.startup(version, name, width)], width).run)
            self.assertEqual((any(draft), draft.codex_startup), (False, True))
        self.entry['agent_version'] = '0.177.3'
        for width in (120, 36):
            draft = terminal.prompt_draft(self.entry, Pane([load(0, width)], width).run)
            self.assertEqual((any(draft), draft.codex_startup), (False, False))

    def test_pictures_wait_for_the_live_box_before_the_first_paste(self):
        # Codex's startup box keeps a pasted path as text, also after the startup (B1684).
        for count in (1, 2):
            for ready in (.5, terminal.CODEX_LIVE_WAIT - .5):
                with self.subTest(count=count, ready=ready):
                    start, pane = self.now, Pane(self.screens(count, 120), 120, late=4)
                    live, pasted_at, run = pane.screen, [], pane.run
                    pane.screen = lambda: (self.startup('0.177.3', 'empty', 120) if self.now < start + ready
                                           else live())

                    def record_paste(command, **options):
                        if command[1] == 'paste-buffer':
                            pasted_at.append(self.now - start)
                        return run(command, **options)

                    terminal.submit(self.entry, paths(count), record_paste)
                    self.assertGreaterEqual(pasted_at[0], ready)
                    self.assertEqual((pane.pastes, pane.enters), (count, 1))

    def test_a_startup_that_does_not_end_gets_no_paste(self):
        for version, name, width in (('0.177.3', 'empty', 120), ('0.180.0', 'empty-filled', 60)):
            for message in (paths(1), paths(2), f'look {paths(1)}', f'/review {paths(1)}'):
                with self.subTest(version=version, message=message):
                    self.entry['agent_version'] = version
                    start, pane = self.now, Pane([self.startup(version, name, width)], width)
                    with self.assertRaisesRegex(terminal.CodexStarting, f'Codex {version} is still starting and cannot '
                                                'attach a picture yet, so Tether typed nothing'):
                        terminal.submit(self.entry, message, pane.run)
                    self.assertEqual((pane.pastes, pane.enters), (0, 0))
                    self.assertLess(self.now - start, terminal.CODEX_LIVE_WAIT + 1)

    def test_text_alone_does_not_wait_for_the_startup(self):
        pane = Pane([self.startup('0.177.3', 'empty', 120)], 120)
        start = self.now
        self.refuse(pane, 'Reply OK')  # This pane never draws the text.
        self.assertEqual(pane.pastes, 1)
        self.assertLess(self.now - start, terminal.PASTE_BUDGET + 1)

    def test_a_draft_typed_during_the_startup_gets_no_paste(self):
        pane = Pane([self.startup('0.177.3', 'empty', 120)], 120)
        pane.screen = lambda: load(1, 120) if self.now > 1 else self.startup('0.177.3', 'empty', 120)
        with self.assertRaises(terminal.DraftError):
            terminal.submit(self.entry, paths(1), pane.run)
        self.assertEqual((pane.pastes, pane.enters), (0, 0))

    def test_a_picture_that_stays_a_plain_path_gets_no_enter(self):
        # Before B1684 one path passed as the message itself, and Tether pressed Enter without the picture.
        self.enterContext(patch.object(terminal.uploads, 'ROOT', Path('/srv/sample/uploads/abcd')))
        one = '/srv/sample/uploads/abcd/10000000-image.png'
        for version in ('0.177.3', '0.180.0'):
            for message in (one, f'{one} {one}'):
                with self.subTest(version=version, message=message):
                    self.entry['agent_version'] = version
                    pane = Pane([load(0, 120), self.startup(version, 'plain-path', 120)], 120, cursor=(47, 36))
                    with self.assertRaisesRegex(terminal.DraftUnverified, 'kept a picture as a plain file path') as caught:
                        terminal.submit(self.entry, message, pane.run)
                    self.assertNotIn('press Enter to send', str(caught.exception))
                    self.assertEqual((pane.pastes, pane.enters), (1, 0))

    def test_a_plain_path_that_scrolls_gets_no_enter(self):
        # A small box shows only the end of the path. That proves a long text, but no picture (review r1 of B1684).
        path = paths(1)
        tail = terminal._DraftRows([path[-40:-20], path[-20:]], complete=False, height=2, width=20, scrolled=True)
        self.assertTrue(path.endswith(''.join(tail)))
        with patch.object(terminal, 'empty_prompt', return_value=terminal._DraftRows([], complete=True, height=0)), \
                patch.object(terminal, 'prompt_draft', return_value=tail), \
                patch.object(terminal, '_long_draft', return_value=True):
            pane = Pane([load(0, 120)], 120)
            with self.assertRaisesRegex(terminal.DraftUnverified, 'kept a picture as a plain file path'):
                terminal.submit(self.entry, path, pane.run)
        self.assertEqual((pane.pastes, pane.enters), (1, 0))

    def test_an_unchecked_version_never_sends_a_plain_path(self):
        # Codex 0.181.0 is not checked. Text beside a picture is pasted for review there, but gets no Enter.
        self.enterContext(patch.object(terminal.uploads, 'ROOT', Path('/srv/sample/uploads/abcd')))
        one = '/srv/sample/uploads/abcd/10000000-image.png'
        empty, plain = drafts.empty('two-rows-120'), lambda text: drafts.with_rows('two-rows-120', [text])
        startup = self.startup('0.180.0', 'empty-filled', 60)
        for version in ('0.181.0', None):
            for message, screens in ((f'Look {one}', [empty, plain('Look'), plain(f'Look {one}')]),
                                     (f'{one} Look', [empty, plain(one)])):
                with self.subTest(version=version, message=message):
                    self.entry['agent_version'] = version
                    pane = Pane(screens, 120)
                    with self.assertRaisesRegex(terminal.DraftUnverified, 'kept a picture as a plain file path'):
                        terminal.submit(self.entry, message, pane.run)
                    self.assertEqual((pane.pastes, pane.enters), (len(screens) - 1, 0))
            with self.subTest(version=version, box='startup'):
                pane = Pane([startup], 60)
                with self.assertRaisesRegex(terminal.CodexStarting, f'^Codex{" " + version if version else ""} is still'):
                    terminal.submit(self.entry, f'Look {one}', pane.run)
                self.assertEqual((pane.pastes, pane.enters), (0, 0))

    def redraws(self):
        """The startup box in the middle of a redraw: without its rules, without its footer, and with neither."""
        rows = self.startup('0.177.3', 'empty', 120).split('\n')
        rule = [index for index, row in enumerate(rows) if '─' * 20 in row]
        self.assertEqual(len(rule), 2)
        bare = ['' if index in rule else row for index, row in enumerate(rows)]
        def cut(screen):
            return '\n'.join(row if index <= rule[1] else '' for index, row in enumerate(screen))
        return {'no rules': '\n'.join(bare), 'no footer': cut(rows), 'neither': cut(bare)}

    def test_a_startup_box_in_a_redraw_gets_no_paste(self):
        startup = self.startup('0.177.3', 'empty', 120)
        for name, redraw in self.redraws().items():
            for first in (startup, redraw):
                if name == 'no footer' and first is redraw:
                    continue  # Narrow live boxes look like this too, and no startup box was seen before it.
                with self.subTest(redraw=name, first='startup' if first is startup else 'redraw'):
                    start, pane = self.now, Pane(self.screens(1, 120), 120)
                    live = pane.screen
                    reads, pasted_at, run = [], [], pane.run

                    def screen():
                        reads.append(self.now)
                        if self.now >= start + 1:
                            return live()
                        return first if len(reads) == 1 else redraw

                    def record(command, **options):
                        if command[1] == 'paste-buffer':
                            pasted_at.append(self.now - start)
                        return run(command, **options)

                    pane.screen = screen
                    terminal.submit(self.entry, paths(1), record)
                    self.assertGreaterEqual(pasted_at[0], 1)
                    self.assertEqual((pane.pastes, pane.enters), (1, 1))

    def test_the_wait_leaves_time_for_the_paste(self):
        # A slow first read uses up the time that the chat waits for an answer.
        startup, real = self.startup('0.177.3', 'empty', 120), terminal.empty_prompt

        def slow(*args, **options):
            self.now += 5
            return real(*args, **options)

        start, pane = self.now, Pane([startup], 120)
        with patch.object(terminal, 'empty_prompt', side_effect=slow), self.assertRaises(terminal.CodexStarting):
            terminal.submit(self.entry, paths(1), pane.run)
        self.assertEqual((pane.pastes, pane.enters), (0, 0))
        self.assertLess(self.now - start, terminal.SEND_BUDGET - terminal.CODEX_LIVE_RESERVE + .5)

    def test_a_picker_that_opens_during_the_wait_ends_it(self):
        startup, real, start = self.startup('0.177.3', 'empty', 120), terminal.prompt_draft, self.now

        def read(*args, **options):
            if self.now > start + .5:
                raise terminal._PickerOpen('Codex has a panel open.')
            return real(*args, **options)

        pane = Pane([startup], 120)
        with patch.object(terminal, 'prompt_draft', side_effect=read), self.assertRaises(terminal._PickerOpen):
            terminal.submit(self.entry, paths(1), pane.run)
        self.assertEqual((pane.pastes, pane.enters), (0, 0))
        self.assertLess(self.now - start, 1)


class PictureRecordTests(unittest.TestCase):
    """Codex 0.177.3 names its own /tmp copy of each picture, not the uploaded file."""

    def show(self, row):
        state = {'messages': []}
        server.codex_consume(state, 7, row, offset=99)
        return state['messages']

    def test_the_chat_shows_labels_and_pictures_and_no_temporary_path(self):
        for count in (1, 2, 6):
            with self.subTest(count=count):
                messages = self.show(record(count))
                self.assertEqual([(m['text'], m['images'], m['image_key']) for m in messages], [(labels(count), count, KEY)])

    def test_typed_text_stays_beside_the_pictures(self):
        message, = self.show(record(2, '[Image #1] fix [Image #2] this'))
        self.assertEqual((message['text'], message['images']), ('[Image #1] fix [Image #2] this', 2))

    def test_an_uploaded_path_still_shows_as_a_path(self):
        message, = self.show(record(1, path='/srv/example/mobile-tmux/uploads/0000000{}-image.png'))
        self.assertEqual(message['text'], '/srv/example/mobile-tmux/uploads/00000001-image.png')
        self.assertNotIn('images', message)

    def test_a_picture_that_the_record_cannot_serve_keeps_its_path(self):
        broken = record(2)
        broken['payload']['content'][4]['image_url'] = 'https://example.com/picture.png'
        for row in (broken, record(1, id=None), record(1, id=''), record(1, '')):
            message, = self.show(row)
            self.assertIn('/tmp/codex-clipboard-ab1Cd.png', message['text'])
            self.assertNotIn('images', message)

    def test_only_a_user_message_has_pictures(self):
        self.assertEqual(codex_messages.copied_pictures(record(1, role='assistant')['payload']), [])

    def test_the_labels_prove_the_send_in_the_transcript(self):
        row = record(2)
        self.assertEqual(terminal._transcript_prompt('codex', row), labels(2))
        self.assertEqual(list(injected_prompts.codex_parts(row)), [labels(2)])

    def test_the_picture_route_serves_only_this_message(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / 'transcript.jsonl'
            other = record(1, id='msg_other')
            compacted = {'type': 'compacted', 'payload': {'replacement_history': [record(1)['payload']]}}
            transcript.write_text(''.join(json.dumps(row) + '\n' for row in (compacted, other, record(2))))
            config = {'agent': 'codex', 'transcript': transcript}
            self.assertEqual(tool_details.message_image(config, KEY, 1), ('image/png', b'picture 2'))
            for key, index in ((KEY, 2), (KEY, -1), ('missing', 0)):
                with self.subTest(key=key, index=index), self.assertRaises(ValueError):
                    tool_details.message_image(config, key, index)


if __name__ == '__main__':
    unittest.main()

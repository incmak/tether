"""Claude 2.1.357: a message of only uploaded pictures (B1629). Real captures: fixtures/claude_2.1.357_picture_draft/."""
import unittest_isolated  # noqa: F401
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agents
import notification_priority
import terminal_input as terminal
import tool_details
from test_claude_21346_long_draft import FakeClaudePane, THREAD

FIXTURES = Path(__file__).parent / 'fixtures' / 'claude_2.1.357_picture_draft'
STAMP = '2099-01-01T12:00:00.000Z'


def load(name):
    return (FIXTURES / f'{name}.ansi').read_text()


def paths(count):
    return ' '.join(str(terminal.uploads.ROOT / f'{number:08x}-image.png') for number in range(count))


def pictures(count):
    return [{'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png',
                                         'data': base64.b64encode(b'picture %d' % number).decode()}}
            for number in range(count)]


class PicturePane(FakeClaudePane):
    """`swallow`: how many Enter presses Claude ignores, with the labels still in the box."""

    def __init__(self, after_paste, *, empty='empty_120', swallow=0, **options):
        super().__init__(after_paste, **options)
        self.empty = load(empty)
        self.sent = options.get('after_enter') or self.empty
        self.kept = self.after_paste[-1]
        self.swallow = swallow

    def run(self, command, **kwargs):
        self.after_enter = self.kept if self.enters <= self.swallow else self.sent
        return super().run(command, **kwargs)


class PictureDraftTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.transcript = directory / 'transcript.jsonl'
        self.transcript.write_text('')
        self.entry = {'id': '%2052', 'agent': 'claude', 'agent_version': '2.1.357', 'thread': THREAD,
                      'transcript': self.transcript}
        self.enterContext(patch.object(terminal, 'verify'))
        self.enterContext(patch.object(terminal.time, 'sleep'))

    def refuse(self, pane, message):
        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(self.entry, message, pane.run)
        self.assertEqual(pane.enters, 0)

    def test_real_captures_send_with_one_enter(self):
        for name, count, empty in (('one_60', 1, 'empty_60'), ('six_60', 6, 'empty_60'), ('two_120', 2, 'empty_120')):
            with self.subTest(name=name):
                pane = PicturePane(load(name), empty=empty)
                terminal.submit(self.entry, paths(count), pane.run)
                self.assertEqual(pane.enters, 1)

    def test_a_swallowed_enter_is_pressed_again(self):
        pane = PicturePane(load('two_120'), swallow=1)
        terminal.submit(self.entry, paths(2), pane.run)
        self.assertEqual(pane.enters, 2)

    def test_other_labels_after_enter_get_no_second_enter(self):
        pane = PicturePane(load('two_120'), swallow=9)
        pane.kept = load('two_120').replace('#37]', '#38]').replace('#36]', '#37]')
        self.assertNotEqual(pane.kept, load('two_120'))
        clock = iter(range(0, 1000, 3))
        with patch.object(terminal.time, 'monotonic', side_effect=lambda: next(clock)), \
                self.assertRaises(terminal.DeliveryUncertain):
            terminal.submit(self.entry, paths(2), pane.run)
        self.assertEqual(pane.enters, 1)

    def test_the_record_of_the_labels_proves_a_send_that_the_screen_cannot(self):
        def record():
            self.transcript.write_text(json.dumps({
                'type': 'user', 'timestamp': STAMP, 'sessionId': THREAD, 'uuid': 'message-1',
                'message': {'role': 'user', 'content': [{'type': 'text', 'text': '[Image #36] [Image #37]'},
                                                        *pictures(2)]}}) + '\n')
        pane = PicturePane(load('two_120'), on_enter=record, after_enter='no box on this screen')
        terminal.submit(self.entry, paths(2), pane.run)
        self.assertEqual(pane.enters, 1)

    def test_a_different_number_of_labels_gets_no_enter(self):
        self.refuse(PicturePane(load('two_120')), paths(1))
        self.refuse(PicturePane(load('two_120')), paths(3))
        self.refuse(PicturePane(load('six_60'), empty='empty_60'), paths(5))

    def test_labels_out_of_order_get_no_enter(self):
        self.refuse(PicturePane(load('two_120').replace('#37]', '#36]')), paths(2))
        self.refuse(PicturePane(load('two_120').replace('#37]', '#39]')), paths(2))

    def test_labels_that_change_before_enter_get_no_enter(self):
        later = load('two_120').replace('#37]', '#38]').replace('#36]', '#37]')
        self.refuse(PicturePane([load('two_120'), later]), paths(2))

    def test_text_beside_the_labels_gets_no_enter(self):
        self.refuse(PicturePane(load('one_60').replace('[Image #53]', '[Image #53] x'), empty='empty_60'), paths(1))

    def test_only_uploads_count_as_pictures(self):
        one = load('one_60')
        for message in ('/tmp/image.png', 'Read the image', f'look {paths(1)}', f'{paths(1)}\nlook', f'{paths(1)} ',
                        str(terminal.uploads.ROOT / 'notes.txt'), str(terminal.uploads.ROOT / '../image.png')):
            with self.subTest(message=message):
                self.assertEqual(terminal._uploaded_pictures(message), 0)
                self.refuse(PicturePane(one, empty='empty_60'), message)

    def test_a_key_during_the_paste_or_a_missing_stamp_gets_no_enter(self):
        self.refuse(PicturePane(load('one_60'), empty='empty_60', clients='99999999999\n'), paths(1))
        self.refuse(PicturePane(load('one_60'), empty='empty_60', stamp=''), paths(1))


class QueuedPictureTests(unittest.TestCase):
    """Claude records a picture message that it took while busy as an attachment with a list prompt."""
    TEXT = '[Image #51] [Image #52]'

    def setUp(self):
        self.record = {'type': 'attachment', 'uuid': 'queued-1', 'timestamp': STAMP, 'origin': {'kind': 'human'},
                       'attachment': {'type': 'queued_command', 'origin': {'kind': 'human'},
                                      'prompt': [{'type': 'text', 'text': self.TEXT}, *pictures(2)]}}

    def test_the_chat_shows_it_once_with_its_pictures(self):
        messages = []
        agents.claude_consume(messages, 1, self.record, lambda text: text)
        self.assertEqual([(m['text'], m['delivery'], m['images'], m['image_key']) for m in messages],
                         [(self.TEXT, 'queued', 2, 'queued-1')])
        self.assertTrue(agents.person_prompt(self.record))

    def test_a_queued_text_prompt_has_no_pictures(self):
        self.record['attachment']['prompt'] = 'run the tests'
        messages = []
        agents.claude_consume(messages, 1, self.record, lambda text: text)
        self.assertEqual(messages[0]['text'], 'run the tests')
        self.assertNotIn('images', messages[0])

    def test_the_picture_route_serves_it(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / 'transcript.jsonl'
            transcript.write_text(json.dumps(self.record) + '\n')
            config = {'agent': 'claude', 'transcript': transcript}
            self.assertEqual(tool_details.message_image(config, 'queued-1', 1), ('image/png', b'picture 1'))
            with self.assertRaises(ValueError):
                tool_details.message_image(config, 'queued-1', 2)

    def test_it_counts_as_a_prompt_for_notifications(self):
        self.assertTrue(notification_priority._claude_prompt(self.record, 'attachment'))


if __name__ == '__main__':
    unittest.main()

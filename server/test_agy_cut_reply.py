"""B1612: agy cuts the middle out of a long reply in transcript.jsonl and keeps it whole in transcript_full.jsonl."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)

import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

import antigravity
import review_links
import server

FIXTURE = Path(__file__).parent / 'fixtures/antigravity_1.6.2_cut_reply'
REQUEST = '004ed9ce'


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


class CutReplyTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('transcript.jsonl', 'transcript_full.jsonl'):
            shutil.copy(FIXTURE / name, self.folder / name)
        self.path, self.whole = self.folder / 'transcript.jsonl', self.folder / 'transcript_full.jsonl'
        self.entry = {'id': '%20', 'agent': 'antigravity', 'thread': 'cut-reply', 'writable': True,
                      'transcript': str(self.path), 'tmux_session': 'work', 'cwd': '/workspace'}
        self.enterContext(patch.object(antigravity, 'CACHE', self.folder))
        self.enterContext(patch.object(server.terminal_replies, 'capture_banner'))
        self.settle()

    def settle(self, age=60):
        at = time.time() - age
        os.utime(self.path, (at, at))

    def write(self, path, records):
        path.write_text(''.join(json.dumps(row) + '\n' for row in records), encoding='utf-8')
        self.settle()

    def replies(self):
        return {'review': server.review_reply(self.entry, REQUEST), 'worker': server.review_worker_reply(self.entry),
                'chat': server.last_reply(self.entry), 'notification': server.notification_reply(self.entry)}

    def test_every_reader_gets_the_whole_reply(self):
        cut, whole = rows(self.path)[-1]['content'], rows(self.whole)[-1]['content']
        self.assertIn('<truncated 2551 bytes>', cut)
        self.assertNotIn('<truncated', whole)
        for reader, reply in self.replies().items():
            with self.subTest(reader):
                self.assertEqual(reply, server.display_text(whole))

    def test_an_unreadable_full_text_leaves_a_clear_line_between_the_kept_ends(self):
        records = rows(self.whole)
        changed = dict(records[-1], content=records[-1]['content'].replace('putBack', 'putback'))
        for case, write in (('another text', lambda: self.write(self.whole, [records[0], changed])),
                            ('another step', lambda: self.write(self.whole, [dict(records[-1], step_index=90)])),
                            ('no file', self.whole.unlink)):
            write()
            for reader, reply in self.replies().items():
                with self.subTest(case, reader=reader):
                    self.assertTrue(reply.startswith('Blocking findings on'))
                    self.assertIn('[Antigravity cut the middle out of this reply, and Tether could not read the full text.', reply)
                    self.assertIn(f'step 88 in {self.whole}', reply)
                    self.assertNotIn('<truncated', reply)
                    self.assertTrue(reply.endswith('Needs you: no'))

    def test_the_review_waits_for_the_full_text_that_agy_writes_last(self):
        late = self.whole.read_text(encoding='utf-8')
        self.whole.unlink()
        self.settle(age=0)
        self.assertIsNone(server.review_reply(self.entry, REQUEST))
        self.whole.write_text(late, encoding='utf-8')
        self.assertEqual(server.review_reply(self.entry, REQUEST), server.display_text(rows(self.whole)[-1]['content']))

    def test_a_quoted_marker_is_plain_text(self):
        # The flag is the only sign of a cut. The whole text of a cut reply can also quote a marker.
        quoted = 'a' * 2048 + '\n<truncated 9 bytes>\n' + 'b' * 2048
        self.assertIs(antigravity.full_reply(record := {'type': 'PLANNER_RESPONSE', 'step_index': 3, 'content': quoted},
                                             self.path), record)
        # The first cut falls inside a character, so agy writes U+FFFD for each byte that it kept.
        whole = 'x' * 2047 + '🪐 quotes \n<truncated 5 bytes>\n' + 'y' * 3000
        raw = whole.encode()
        cut = (raw[:2048] + f'\n<truncated {len(raw) - 4096} bytes>\n'.encode() + raw[-2048:]).decode('utf-8', 'replace')
        row = dict(record, content=cut, truncated_fields=['content'])
        self.write(self.whole, [dict(record, content=whole)])
        self.assertEqual(antigravity.full_reply(row, self.path)['content'], whole)

    def test_an_unknown_cut_keeps_the_first_and_last_lines(self):
        row = {'type': 'PLANNER_RESPONSE', 'step_index': 3, 'truncated_fields': ['content'],
               'content': 'APPROVED\nstart [... omitted ...] end\nNeeds you: no'}
        lines = antigravity.full_reply(row, self.path)['content'].splitlines()
        self.assertEqual((lines[0], lines[-1]), ('APPROVED', 'Needs you: no'))
        self.assertIn('Antigravity cut the middle', '\n'.join(lines))

    def test_a_bounded_relay_names_the_file_with_the_whole_text(self):
        relayed = review_links._bounded_reply('x' * 12001, self.entry)
        self.assertTrue(relayed.endswith(f'Full reply: {self.whole}]'))
        claude = dict(self.entry, agent='claude')
        self.assertTrue(review_links._bounded_reply('x' * 12001, claude).endswith(f'Full reply: {self.path}]'))


if __name__ == '__main__':
    unittest.main()

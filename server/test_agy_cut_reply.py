"""B1612: agy cuts the middle out of a long reply in transcript.jsonl and keeps it whole in transcript_full.jsonl."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)

import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import antigravity
import helper_tabs
import review_links
import server

FIXTURE = Path(__file__).parent / 'fixtures/antigravity_1.6.2_cut_reply'
REQUEST = '004ed9ce'
NOTICE = '[Antigravity cut the middle out of this reply'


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
        # The first cut falls inside a character, so agy leaves the character out and counts it.
        whole = 'x' * 2047 + '🪐 quotes \n<truncated 5 bytes>\n' + 'y' * 3000
        raw = whole.encode()
        cut = (raw[:2047] + f'\n<truncated {len(raw) - 4095} bytes>\n'.encode() + raw[-2048:]).decode()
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

    def test_a_cut_that_leaves_out_a_split_character_is_restored(self):
        whole = 'a' * 2046 + '🪐' + 'é filler\n' * 400 + '🪐' + 'b' * 2045
        cut = 'a' * 2046 + f'\n<truncated {len(whole.encode()) - 2046 - 2045} bytes>\n' + 'b' * 2045
        records = rows(self.path)
        self.write(self.path, [records[0], dict(records[-1], content=cut)])
        self.write(self.whole, [records[0], dict(records[-1], content=whole)])
        self.assertEqual(server.last_reply(self.entry), whole)
        self.whole.unlink()
        antigravity._full_content.cache_clear()
        reply = server.last_reply(self.entry)
        self.assertIn(NOTICE, reply)
        self.assertNotIn('<truncated', reply)

    def test_the_chat_shows_the_whole_prompt_and_keeps_the_receipt_key_on_the_cut_row(self):
        reply = rows(self.path)[-1]
        prompt = 'First line.\n' + 'middle 🪐 line\n' * 400 + 'Last line.'
        raw = f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nsynthetic\n</ADDITIONAL_METADATA>'.encode()
        cut = antigravity._exported(raw)
        self.assertIn('<truncated ', cut)
        row = {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'step_index': 80, 'created_at': reply['created_at'],
               'content': cut, 'truncated_fields': ['content']}
        whole = dict(row, content=raw.decode(), truncated_fields=[])
        self.write(self.path, [row, reply])
        self.write(self.whole, [whole, *rows(self.whole)])

        def shown():
            with patch.object(antigravity, 'native_input_key', return_value='receipt') as key:
                message = server.snapshot(self.entry)['messages'][0]
            self.assertEqual(key.call_args.args[0], row)
            self.assertEqual((message['role'], message['id'], message['agy_input']), ('user', '80', 'receipt'))
            return message['text']

        self.assertEqual(shown(), prompt)
        for case, records in (('another text', [dict(whole, content=whole['content'].replace('First', 'Other'))]),
                              ('another step', [dict(whole, step_index=81)]),
                              ('another time', [dict(whole, created_at='2026-01-01T00:00:00Z')])):
            with self.subTest(case):
                self.write(self.whole, records)
                antigravity._full_content.cache_clear()
                self.assertEqual(shown(), server.display_text(antigravity.user_request(cut)))
        self.whole.unlink()
        self.assertIn('<truncated ', shown())

    def test_wait_gives_the_whole_1_6_3_reply_and_says_when_it_is_cut(self):
        for name in ('transcript.jsonl', 'transcript_full.jsonl'):
            shutil.copy(FIXTURE.with_name('antigravity_1.6.3_long_reply') / name, self.folder / name)
        whole = rows(self.whole)[-1]['content']
        self.assertIn('quotes <truncated 4711 bytes> as plain text', whole)
        caller, helper = {'id': '%12'}, dict(self.entry, id='%13')
        record = {'owner_pane': '%12', 'sent_at': 1000, 'before': helper_tabs.digest('Old reply')}

        def wait():
            with patch.object(helper_tabs, 'load', return_value=(True, record)), patch.object(helper_tabs, 'check'), \
                    patch.object(helper_tabs, 'mark_reported'), patch.object(helper_tabs, 'verified_thread', return_value='t'):
                return helper_tabs.poll({'pane': '%13'}, caller, [caller, helper], None, lambda _: {'state': 'Idle'}, server.last_reply,
                                        lambda _: {'finished': 1001}, now=lambda: 1010, reply_cut=server.reply_cut)

        self.assertEqual(wait(), {'status': 'finished', 'pane': '%13', 'reply': whole, 'truncated': False})
        self.whole.unlink()
        antigravity._full_content.cache_clear()
        result = wait()
        self.assertEqual((result['status'], result['truncated']), ('finished', True))
        self.assertIn(NOTICE, result['reply'])
        # A whole reply that quotes the notice is not cut.
        records = rows(self.path)
        self.write(self.path, [records[0], {**records[-1], 'content': result['reply'], 'truncated_fields': []}])
        self.assertEqual(wait(), dict(result, truncated=False))

    def test_the_agent_routes_pass_the_cut_flag(self):
        for module, path in ((server.agent_tabs, server.agent_tabs.PATH), (server.coordinator, server.coordinator.PATH)):
            with self.subTest(path), patch.object(module, 'serve') as serve:
                raw = b'{"action": "wait"}'
                handler = object.__new__(server.Handler)
                handler.path, handler.command, handler.client_address = path, 'POST', ('127.0.0.1', 1234)
                handler.rfile = io.BytesIO(raw)
                handler.headers = {'Host': 'localhost', 'Origin': 'http://localhost', 'X-Codex-Mobile': '1',
                                   'Content-Length': str(len(raw))}
                handler.deny, handler.respond = Mock(return_value=False), Mock()
                handler.do_POST()
                self.assertIs(serve.call_args.kwargs['reply_cut'], server.reply_cut)


if __name__ == '__main__':
    unittest.main()

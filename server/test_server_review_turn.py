"""The review watcher reads native turns and checks saved-cap prompt provenance."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import injected_prompts
import server
from test_notification_priority import claude, codex


class ReviewTurnOpenTests(unittest.TestCase):
    def test_only_codex_rollout_with_an_open_turn_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'rollout.jsonl'
            entry = {'agent': 'codex', 'transcript': str(path)}
            self.assertFalse(server.review_turn_open({'agent': 'codex'}))
            self.assertFalse(server.review_turn_open(dict(entry, transcript=path)))
            self.assertFalse(server.review_turn_open(entry))

            with path.open('w') as stream:
                stream.write(json.dumps({'type': 'event_msg', 'timestamp': '2026-12-05T12:00:00Z',
                                         'payload': {'type': 'task_started'}}) + '\n')
            self.assertFalse(server.review_turn_open(dict(entry, agent='claude')))
            self.assertTrue(server.review_turn_open(entry))

            with path.open('a') as stream:
                stream.write(json.dumps({'type': 'event_msg', 'timestamp': '2026-12-05T12:01:00Z',
                                         'payload': {'type': 'task_complete'}}) + '\n')
            self.assertFalse(server.review_turn_open(entry))


class SavedReviewTurnSourceTests(unittest.TestCase):
    START = '2026-12-05T12:00:00Z'
    END = '2026-12-05T12:01:00Z'
    THREAD = '17b9c72a-a916-46a0-bc10-bc41a8c6249a'
    OTHER_THREAD = 'b9f98ea7-fffc-42fe-b94e-8d231cf3b019'
    NOTE = '[Working directory changed to /srv/project. Run commands and resolve relative paths there.] '

    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'transcript.jsonl'
        self.enterContext(patch.object(injected_prompts, 'ROOT', self.path.parent / 'receipts'))
        self.enterContext(patch.object(server, 'terminal_submit'))
        self.enterContext(patch.object(server, 'task_user_delivery'))
        for name in ('TASK_AUTOMATED', 'TASK_USER_PROMPTS', 'TASK_SEND_AT'):
            self.enterContext(patch.object(server, name, {}, create=True))

    def entry(self, agent):
        return dict(id='%13', thread=self.THREAD, agent=agent, transcript=str(self.path),
                    registry=True, codex_binding='open')

    def deliver(self, entry, prompt, *, user):
        with server.SEND_LOCK:
            server.submit_locked(prompt, entry, user=user, exact=True)

    @staticmethod
    def lines(*records):
        return ''.join(json.dumps(record) + '\n' for record in records).encode()

    def test_saved_reader_classifies_claude_and_codex_deliveries_with_or_without_folder_note(self):
        for agent, native in (('claude', claude), ('codex', codex)):
            for note in ('', self.NOTE):
                for user, expected in ((True, 'user'), (False, 'tether')):
                    with self.subTest(agent=agent, folder_note=bool(note), user=user):
                        entry = self.entry(agent)
                        prompt = 'Mak asks for more rounds' if user else 'Agent asks for another pass'
                        self.deliver(entry, note + prompt, user=user)
                        text = note + prompt
                        if agent == 'claude':
                            text = f'<pasted_content id="349c">\n{text}\n</pasted_content id="349c">'
                        record = native('user', text, timestamp=self.START)
                        if agent == 'codex':
                            payload = record['payload']
                            payload['content'].insert(0, {'type': 'input_text', 'text': '# AGENTS.md instructions'})
                            payload['internal_chat_message_metadata_passthrough'] = {
                                'content_item_kinds': ['agents_md.instructions', 'text'],
                                'content_item_metadata': [{'provenance': {'type': 'agents_md'}},
                                                          {'provenance': {'type': 'user'}}],
                            }
                        self.path.write_bytes(self.lines(record, native('assistant', 'Done', timestamp=self.END)))
                        self.assertEqual(server.saved_review_turn_source(entry)[0], expected)
                        self.assertEqual(server.review_turn_source(entry)[0], 'user')

    def test_saved_reader_checks_recorded_prompt_in_the_same_pane_and_thread(self):
        entry = self.entry('codex')
        self.deliver(entry, 'Continue reviewing', user=True)
        self.path.write_bytes(self.lines(codex('user', 'Continue reviewing', timestamp=self.START)))
        self.assertEqual(server.saved_review_turn_source(entry)[0], 'user')
        for other in (dict(entry, id='%14'), dict(entry, thread=self.OTHER_THREAD)):
            with self.subTest(pane=other['id'], thread=other['thread']):
                self.assertEqual(server.saved_review_turn_source(other)[0], 'unconfirmed')
        with patch.object(server, 'TASK_USER_PROMPTS', {}):  # A backend restart drops in-memory evidence.
            self.assertEqual(server.saved_review_turn_source(entry)[0], 'unconfirmed')

    def test_saved_reader_gives_automated_evidence_precedence_for_the_same_prompt(self):
        entry = self.entry('claude')
        prompt = 'Continue reviewing'
        self.deliver(entry, self.NOTE + prompt, user=False)
        self.deliver(entry, prompt, user=True)
        self.path.write_bytes(self.lines(claude('user', prompt, timestamp=self.START)))
        self.assertEqual(server.saved_review_turn_source(entry)[0], 'tether')

    def test_saved_reader_keeps_only_sixteen_verified_user_deliveries_and_prunes_closed_panes(self):
        entry = self.entry('codex')
        other = dict(entry, id='%14')
        for index in range(17):
            self.deliver(entry, f'Prompt {index}', user=True)
        self.deliver(other, 'Prompt 16', user=True)
        self.deliver(dict(entry, codex_binding=''), 'Unverified send', user=True)
        for prompt, expected in (('Prompt 0', 'unconfirmed'), ('Prompt 1', 'user'), ('Unverified send', 'unconfirmed')):
            with self.subTest(prompt=prompt):
                self.path.write_bytes(self.lines(codex('user', prompt, timestamp=self.START)))
                self.assertEqual(server.saved_review_turn_source(entry)[0], expected)
        self.path.write_bytes(self.lines(codex('user', 'Prompt 16', timestamp=self.START)))
        tree = Mock(options={entry['id']: object()})
        with patch.object(server, 'live_task_tree', return_value=tree), \
                patch.object(server.task_tree_close, 'clear_obsolete_marks'), patch.object(server.TASK_CLOSER, 'observe'):
            server.task_close_sweep([entry])
        self.assertEqual(server.saved_review_turn_source(entry)[0], 'user')
        self.assertEqual(server.saved_review_turn_source(other)[0], 'unconfirmed')

    def test_saved_reader_refuses_malformed_json_in_the_wider_tail(self):
        entry = self.entry('codex')
        prompt = 'Review this again'
        self.deliver(entry, prompt, user=True)
        reply = self.lines(codex('assistant', 'Done', timestamp=self.END))
        self.path.write_bytes(self.lines(codex('user', prompt, timestamp=self.START)) + b'{broken}\n' + reply)
        with patch.object(server, 'NOTIFICATION_TAIL_BYTES', len(reply)):
            with self.assertRaises(injected_prompts.ReceiptsUnreadable):
                server.saved_review_turn_source(entry)

    def test_saved_reader_ignores_a_clipped_line_but_checks_an_aligned_first_line(self):
        entry = self.entry('claude')
        prompt = 'Check another round'
        self.deliver(entry, prompt, user=True)
        turn = self.lines(claude('user', prompt, timestamp=self.START), claude('assistant', 'Done', timestamp=self.END))
        old = self.lines(claude('user', 'Earlier task with a long message'))
        bad = b'{broken}\n'
        self.path.write_bytes(old + bad + turn)
        with patch.object(server, 'NOTIFICATION_TAIL_BYTES', len(turn) + len(bad) - 1):
            self.assertEqual(server.saved_review_turn_source(entry)[0], 'user')
        with patch.object(server, 'NOTIFICATION_TAIL_BYTES', len(turn) + len(bad)):
            self.assertEqual(server.review_turn_source(entry)[0], 'user')
            with self.assertRaises(injected_prompts.ReceiptsUnreadable):
                server.saved_review_turn_source(entry)

    def test_saved_antigravity_reader_checks_the_whole_export_for_the_latest_prompt(self):
        entry = self.entry('antigravity')
        rewritten = self.lines(dict(type='USER_INPUT', step_index=1, content='Old terminal prompt'),
                               dict(type='AGENT_RESPONSE', step_index=2, content='Old reply'))
        for user, prompt, expected in ((True, 'Mak requests another review', 'user'),
                                       (False, 'Agent requests another review', 'tether')):
            with self.subTest(user=user):
                self.deliver(entry, prompt, user=user)
                latest = self.lines(dict(type='USER_INPUT', step_index=3, content=prompt, timestamp=self.START),
                                    dict(type='AGENT_RESPONSE', step_index=4, content='Reviewed', timestamp=self.END))
                self.path.write_bytes(latest + rewritten)
                with patch.object(server, 'NOTIFICATION_TAIL_BYTES', len(rewritten) + 1):
                    source, started, _ = server.saved_review_turn_source(entry)
                    self.assertEqual(source, expected)
                    self.assertIsNotNone(started)

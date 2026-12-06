"""The review watcher reads the open turn from a Codex rollout."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
from pathlib import Path
import tempfile
import unittest

import server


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

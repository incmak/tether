import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import io
import subprocess
import unittest
from unittest.mock import Mock, patch

import server

UNAVAILABLE = (503, {'error': 'The conversation is currently unavailable.'})


class GetUnavailableLogTest(unittest.TestCase):
    """B1801: the GET catch-all 503 names its cause in the journal and keeps its answer."""

    def get(self, path, error, target='choose'):
        handler = object.__new__(server.Handler)
        handler.path = path
        handler.deny = Mock(return_value=False)
        handler.respond = Mock()
        journal = io.StringIO()
        with patch.object(server, target, side_effect=error), patch.object(server.sys, 'stderr', journal):
            handler.do_GET()
        self.assertEqual(handler.respond.call_args.args, UNAVAILABLE)
        return journal.getvalue().splitlines()

    def test_tmux_timeout_names_the_subcommand_and_the_pane(self):
        error = subprocess.TimeoutExpired(['tmux', 'capture-pane', '-p', '-t', '%12', 'secret typed text'], 5)
        lines = self.get('/mobile/api/chat?session=%2512', error)
        self.assertEqual(len(lines), 1)
        self.assertIn('GET /mobile/api/chat session=%12 unavailable', lines[0])
        self.assertIn('TimeoutExpired: capture-pane', lines[0])
        self.assertIn('at server.py:', lines[0])
        self.assertNotIn('secret', lines[0])

    def test_os_error_logs_its_errno_not_its_path(self):
        error = FileNotFoundError(2, 'No such file', '/srv/project/private.jsonl')
        [line] = self.get('/mobile/api/chat?session=%2512', error)
        self.assertIn('FileNotFoundError: ENOENT', line)
        self.assertNotIn('/srv/', line)

    def test_value_error_logs_only_its_type_and_skips_odd_ids(self):
        [line] = self.get('/mobile/api/chat?session=two%20words', ValueError('user text here'))
        self.assertIn('GET /mobile/api/chat unavailable', line)
        self.assertIn(': ValueError at server.py:', line)
        self.assertNotIn('user text', line)
        self.assertNotIn('two words', line)

    def test_os_error_without_errno_logs_only_its_type(self):
        [line] = self.get('/mobile/api/chat?session=%2512', TimeoutError())
        self.assertIn('unavailable, load', line)
        self.assertRegex(line, r': TimeoutError at server.py:')

    def test_closed_browser_logs_nothing(self):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/chat?session=%2512'
        handler.deny = Mock(return_value=False)
        handler.respond = Mock()
        journal = io.StringIO()
        with patch.object(server, 'choose', side_effect=BrokenPipeError(32, 'Broken pipe')), \
                patch.object(server, 'connection_closed', return_value=True), patch.object(server.sys, 'stderr', journal):
            handler.connection = object()
            handler.do_GET()
        handler.respond.assert_not_called()
        self.assertTrue(handler.close_connection)
        self.assertEqual(journal.getvalue(), '')


if __name__ == '__main__':
    unittest.main()

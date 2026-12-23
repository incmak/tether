import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import redirect_stderr, redirect_stdout
import io
import subprocess
import unittest
from unittest.mock import patch

import agent_send_log_cli as cli
import server
import terminal_input

ALERT = 'Watch W76 alert not sent to %15 (failure 1, next try in 10s): DraftUnverified: x'
REFUSED = '/mobile/api/message refused: DraftError: x'
AGENT = '/mobile/api/agent-tab refused: DraftError: x'


class SendLogTests(unittest.TestCase):
    def setUp(self):
        with patch('sys.stderr', new_callable=io.StringIO) as journal:
            server._log_failed_send({'id': '%1564', 'agent': 'claude'}, 'hello', terminal_input.DraftUnverified(), 4.2)
        self.sent = journal.getvalue().strip()
        self.lines = ['GET /mobile/api/message 200', self.sent, ALERT, AGENT, REFUSED]

    def run_cli(self, *args, returncode=0, stderr=''):
        out, err = io.StringIO(), io.StringIO()
        result = subprocess.CompletedProcess([], returncode, '\n'.join(self.lines), stderr)
        with patch.object(cli.subprocess, 'run', return_value=result), redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue().splitlines(), err.getvalue()

    def test_shows_every_failed_send_as_the_server_writes_it(self):
        self.assertEqual(self.run_cli(), (0, [self.sent, ALERT, AGENT, REFUSED], ''))

    def test_pane_matches_whole_ids_and_limit_keeps_the_newest(self):
        self.assertEqual(self.run_cli('--pane', '%15')[1], [ALERT])
        self.assertEqual(self.run_cli('--pane', '%1564')[1], [self.sent])
        self.assertEqual(self.run_cli('--pane', '%2')[1], ['No failed sends in the journal for that time.'])
        self.assertEqual(self.run_cli('--limit', '1')[1], [REFUSED])

    def test_an_unreadable_journal_is_not_reported_as_no_failures(self):
        self.assertEqual(self.run_cli(returncode=1, stderr='bad time'), (1, [], 'bad time\n'))


if __name__ == '__main__':
    unittest.main()

"""The agent command: no live tmux or agent. The fake tmux fails, as it does in Codex's sandbox, unless a test says otherwise."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError

import agent_backlog_cli as cli
import audit
import backlog
import paths

ENV = {'TMUX': '/tmp/invented/default,123,7', 'TMUX_PANE': '%12', 'CLAUDE_CODE_SESSION_ID': 'claude-chat', 'CODEX_THREAD_ID': 'codex-thread'}


class BacklogCliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / 'home'
        self.repo = self.home / 'code' / 'tether'
        (self.repo / '.git').mkdir(parents=True)
        (self.repo / 'server').mkdir()
        for patch in (mock.patch.object(paths, 'TETHER', self.root / 'tether'), mock.patch.object(paths, 'HOME', self.home),
                      mock.patch.object(paths, 'CONFIG', self.root / 'config'),
                      mock.patch.dict(os.environ, ENV, clear=True), mock.patch.object(cli.subprocess, 'run', side_effect=OSError('blocked'))):
            patch.start()
            self.addCleanup(patch.stop)
        here = os.getcwd()
        os.chdir(self.repo / 'server')
        self.addCleanup(os.chdir, here)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def text(self):
        return (backlog.folder() / 'BACKLOG.md').read_text()

    def test_each_agent_records_its_own_chat_under_the_repository(self):
        self.assertEqual(self.run_cli('add', '--agent', 'codex', 'One')[0], 0)
        self.assertEqual(self.run_cli('add', '--agent', 'claude', 'Two')[0], 0)
        self.assertEqual(self.text(), '## tether\n- [ ] One (codex · tmux $7 · pane %12 · chat codex-thread) #B1\n'
                                      '- [ ] Two (claude · tmux $7 · pane %12 · chat claude-chat) #B2\n')

    def test_direct_cli_audit_uses_the_calling_pane(self):
        self.enterContext(mock.patch.object(audit, '_TABS', {}))
        self.assertEqual(self.run_cli('add', 'Fix login')[0], 0)
        entry, = audit.query()['entries']
        self.assertEqual(entry['kind'], 'backlog.add')
        self.assertEqual(entry['actor'], {'source': 'agent-cli', 'pane': '%12'})
        self.assertEqual(entry['project'], 'tether')

    def test_list_detail_and_done(self):
        self.run_cli('add', '--agent', 'codex', 'Fix login')
        self.assertEqual(self.run_cli('detail', 'login', 'Happens on phones')[0], 0)
        code, out, _ = self.run_cli('list', '--details')
        self.assertEqual(code, 0)
        self.assertIn('tether:\n- [ ] Fix login', out)
        self.assertIn('  - Happens on phones', out)
        self.assertEqual(self.run_cli('done', 'login'), (0, 'Done: B1 Fix login\n', ''))
        self.assertEqual(self.run_cli('list')[1].strip(), 'No open items.')

    def test_list_is_one_line_for_each_item_and_show_has_the_rest(self):
        """B74: the detail lines and who added an item were most of `list`. They stay one command away."""
        self.assertEqual(self.run_cli('add', '--agent', 'codex', 'Fix login', '--detail', 'Happens on phones', '--detail', 'See auth.py')[1],
                         'Added: B1 Fix login\n')
        self.run_cli('add', '--agent', 'claude', 'Plain one')
        self.assertEqual(self.run_cli('list'), (0, 'tether:\n- B1 Fix login [2 detail lines]\n- B2 Plain one\n\n'
                                                   'The detail lines of an item: show B12.\n', ''))
        whole = ('- [ ] Fix login (codex · tmux $7 · pane %12 · chat codex-thread) #B1\n  - Happens on phones\n  - See auth.py\n')
        self.assertEqual(self.run_cli('show', 'B1'), (0, whole, ''))
        self.assertEqual(self.run_cli('show', 'login')[1], whole)
        # start hands the tab the details of its item; list then names who has it, without the chat or the tmux session
        self.assertEqual(self.run_cli('start', 'B1', '--agent', 'claude')[1], 'Started: B1 Fix login\n  - Happens on phones\n  - See auth.py\n')
        self.assertEqual(self.run_cli('start', 'B2', '--agent', 'claude')[1], 'Started: B2 Plain one\n')
        self.assertIn('- B1 Fix login [doing: claude · pane %12] [2 detail lines]\n- B2 Plain one [doing: claude · pane %12]\n', self.run_cli('list')[1])
        self.assertEqual(self.run_cli('reword', 'B2', 'Plainer')[1], 'Reworded: B2 Plainer\n')
        self.assertEqual(self.run_cli('move', 'B2', 'other')[1], 'Moved to other: B2 Plainer\n')
        # no detail lines anywhere: no hint. A finished item still shows, by ID; nothing matches: a clear error.
        self.run_cli('done', 'B1', 'fixed')
        self.run_cli('add', 'Third')
        self.assertEqual(self.run_cli('list')[1], 'tether:\n- B3 Third\n')
        self.assertIn('- [x] Fix login', self.run_cli('show', 'B1')[1])
        code, out, err = self.run_cli('show', 'B99')
        self.assertEqual((code, out), (1, ''))
        self.assertIn('No item B99', err)

    def test_start_prints_the_details_of_an_item_that_has_no_id_yet(self):
        """An item typed into the file gets its ID when the file is next read. start must not need the ID."""
        backlog.folder().mkdir(parents=True)
        (backlog.folder() / 'BACKLOG.md').write_text('- [ ] Typed by hand\n  - Doing: codex · pane %1\n  - its why\n\n  - after a blank line\n- [ ] Other\n  - not this\n')
        for query in ('Typed by hand', 'typed'):
            code, out, _ = self.run_cli('start', query, '--agent', 'claude')
            self.assertEqual((code, out.split('\n', 1)[1]), (0, '  - its why\n  - after a blank line\n'))
        self.assertIn('- B1 Typed by hand [doing: claude · pane %12] [2 detail lines]\n- B2 Other [1 detail line]', self.run_cli('list')[1])

    def test_a_clear_error_for_no_match(self):
        code, _, err = self.run_cli('done', 'nothing')
        self.assertEqual(code, 1)
        self.assertIn('No open item matches', err)

    def test_priority_command_marks_and_clears_an_open_item(self):
        backlog.add('Fix login', project='tether')
        self.assertEqual(self.run_cli('priority', 'B1'), (0, 'Priority on: B1 Fix login\n', ''))
        self.assertIn('  - Priority: yes\n', self.text())
        self.assertEqual(self.run_cli('priority', 'B1', '--off'), (0, 'Priority off: B1 Fix login\n', ''))
        self.assertNotIn('Priority:', self.text())

    def test_next_reports_priority_or_none_without_a_server_call(self):
        with mock.patch.object(cli.agent_tab_cli, 'connection') as connection:
            backlog.add('Inbox', details=['Priority: yes'])
            self.assertEqual(self.run_cli('next'), (0, 'none: no open item is left in tether. Stop.\n', ''))
            backlog.add('Regular item', project='other')
            backlog.add('Important item', project='other', details=['Priority: yes'])
            self.assertEqual(self.run_cli('next', '--project', 'other'),
                             (0, 'priority: 1 open priority item(s). Take one of these first:\n- B3 Important item\n', ''))
        connection.assert_not_called()

    def test_next_holds_when_the_tab_count_cannot_be_read(self):
        backlog.add('Candidate', project='tether')
        prefix = 'hold: Tether could not count the working agent tabs'
        suffix = 'Do not start a new backlog tab.\n'
        with mock.patch.object(cli.agent_tab_cli, 'connection') as connection:
            with mock.patch.dict(os.environ, {'TMUX_PANE': ''}):
                self.assertEqual(self.run_cli('next'), (0, f'{prefix} (Run this inside a Tether tab.). {suffix}', ''))
            connection.assert_not_called()
            http_error = HTTPError('http://localhost', 503, 'Unavailable', {}, io.BytesIO(b'{"error":"Try again."}'))
            for error, reason in ((PermissionError('Blocked'), 'Blocked'), (http_error, 'Try again.')):
                with self.subTest(reason=reason):
                    connection.side_effect = error
                    self.assertEqual(self.run_cli('next'), (0, f'{prefix} ({reason}). {suffix}', ''))
            connection.side_effect = None
            opener = mock.MagicMock()
            connection.return_value = (opener, mock.sentinel.request)
            read = opener.open.return_value.__enter__.return_value.read
            for reply in (b'invalid JSON', b'{}', b'{"session":"$7","working":[]}',
                          b'{"session":"$7","working":[],"unknown":[{"name":"Incomplete"}]}'):
                with self.subTest(reply=reply):
                    read.return_value = reply
                    self.assertEqual(self.run_cli('next'), (0, f'{prefix} (Invalid working tab reply.). {suffix}', ''))

    def test_next_holds_at_the_limit_and_picks_below_it(self):
        backlog.add('Candidate', project='tether')
        working = [dict(pane=f'%{at}', name=f'Tab {at}', agent='codex') for at in range(1, 5)]
        unknown = [dict(pane='%5', name='Tab 5', agent='antigravity')]
        opener = mock.MagicMock()
        read = opener.open.return_value.__enter__.return_value.read
        with mock.patch.object(cli.agent_tab_cli, 'connection', return_value=(opener, mock.sentinel.request)) as connection:
            read.return_value = json.dumps(dict(session='$7', working=working, unknown=unknown)).encode()
            self.assertEqual(self.run_cli('next'), (0,
                'hold: 5 other agent tabs are working in this session (limit 5): Tab 1, Tab 2, Tab 3, Tab 4, '
                'Tab 5 (state unknown). Do not start a new backlog tab.\n', ''))
            read.return_value = json.dumps(dict(session='$7', working=working[1:], unknown=unknown)).encode()
            self.assertEqual(self.run_cli('next'), (0,
                'pick: 4 other agent tabs are working in this session (limit 5). Pick the open item you judge most valuable, '
                'not simply the oldest. Skip items that need a product, business or safety decision from the user.\n'
                '- B1 Candidate\n', ''))
        connection.assert_called_with({'action': 'working', 'session': '%12'})

    def test_release_and_next_free_a_claim_only_when_tether_finds_its_tab_gone(self):
        backlog.add('Stuck', project='tether')
        backlog.start('B1', 'claude · pane %2094')
        replies = []

        def ask(body, what):
            self.assertEqual(body, {'action': 'claims', 'lines': ['  - Doing: claude · pane %2094']})
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        with mock.patch.object(cli, '_ask', side_effect=ask), \
                mock.patch.object(cli, '_working_tabs', return_value=([], [])):
            replies[:] = [ValueError('503'), {'gone': [False]}, {'gone': 'bad'}]
            for _ in range(3):
                code, out, err = self.run_cli('release', 'B1')
                self.assertEqual((code, out), (1, ''))
                self.assertIn('Only that tab can release it', err)
            replies[:] = [{'gone': [True]}]
            self.assertEqual(self.run_cli('next')[1], 'pick: 0 other agent tabs are working in this session (limit 5). '
                             'Pick the open item you judge most valuable, not simply the oldest. Skip items that need a '
                             'product, business or safety decision from the user.\n- B1 Stuck (its last tab is gone)\n')
            replies[:] = [{'gone': [True]}]
            self.assertEqual(self.run_cli('release', 'B1'), (0, 'Released: B1 Stuck\n', ''))
        self.assertIn('  - Claim lost: claude · pane %2094\n', self.text())

    def test_done_and_detail_refuse_a_tab_that_lost_its_claim(self):
        backlog.add('Item')
        backlog.start('B1', 'codex · pane %12 · chat codex-thread', '', None, '%12', 'codex-thread')
        backlog.start('B1', 'codex · pane %40 · chat other', '', None, '%40', 'other')
        for args in (('done', 'B1', 'x'), ('detail', 'B1', 'late')):
            code, out, err = self.run_cli(*args)
            self.assertEqual((code, out), (1, ''))
            self.assertIn('B1: another tab took this item over and this tab lost its claim. It is in progress by codex · pane %40', err)
        self.assertEqual(self.run_cli('start', 'B1')[0], 0)
        self.assertEqual(self.run_cli('done', 'B1', 'fixed'), (0, 'Done: B1 Item\n', ''))

    def test_archive_reports_a_dry_run_then_moves_the_finished_items(self):
        self.assertEqual(self.run_cli('add', 'Keep')[0], 0)
        self.assertEqual(self.run_cli('add', 'Finish')[0], 0)
        self.assertEqual(self.run_cli('done', 'B2', 'shipped')[0], 0)
        code, out, err = self.run_cli('archive', '--dry-run')
        self.assertEqual((code, err), (0, ''))
        self.assertTrue(out.startswith('Would move 1 finished items to DONE.md.'), out)
        self.assertIn('Finish', backlog.read()['text'])
        code, out, _ = self.run_cli('archive')
        self.assertTrue(out.startswith('Moved 1 finished items'), out)
        self.assertNotIn('Finish', backlog.read()['text'])
        self.assertIn('Finish', (backlog.folder() / 'DONE.md').read_text())

    def test_project_name(self):
        self.assertEqual(cli.project_name(self.repo / 'server'), 'tether')
        self.assertEqual(cli.project_name(self.home), '')
        worktree = self.home / 'lanes' / 'feature'
        worktree.mkdir(parents=True)
        (worktree / '.git').write_text(f'gitdir: {self.repo}/.git/worktrees/feature\n')
        self.assertEqual(cli.project_name(worktree), 'tether')
        plain = self.home / 'notes dir!'
        plain.mkdir()
        self.assertEqual(cli.project_name(plain), 'notes dir')
        self.assertEqual(cli.project_name(self.home / 'gone' / 'missing'), 'missing')

    def test_tmux_answer_wins_over_the_variable_after_a_merge(self):
        with mock.patch.object(cli.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout='$9\n')):
            self.assertIn('tmux $9 · pane %12', cli.source('codex'))

    def test_missing_or_odd_values_stay_out(self):
        with mock.patch.dict(os.environ, {'TMUX_PANE': '%12; rm', 'CODEX_THREAD_ID': 'x y)'}):
            self.assertEqual(cli.source('codex'), 'codex')
        with mock.patch.dict(os.environ, clear=True):
            self.assertEqual(cli.source('claude'), 'claude')

    def test_empty_text_fails_and_writes_nothing(self):
        code, _, err = self.run_cli('add', '--agent', 'codex', '  ')
        self.assertEqual(code, 1)
        self.assertIn('Backlog error', err)
        self.assertFalse((backlog.folder() / 'BACKLOG.md').exists())

    def test_target_flag_on_add_detail_show_and_next(self):
        self.assertEqual(
            self.run_cli('add', '--agent', 'claude', 'Check 3G stall', '--target', 'chat opens under 1 s on 3G', '--detail', 'Check HTTP/2'),
            (0, 'Added: B1 Check 3G stall\n', ''),
        )
        self.assertEqual(self.run_cli('add', '--agent', 'claude', 'Plain item'), (0, 'Added: B2 Plain item\n', ''))
        self.assertIn('  - Target: chat opens under 1 s on 3G\n', self.run_cli('show', 'B1')[1])
        self.assertEqual(self.run_cli('detail', 'B2', '--target', 'zero flakes in 50 runs'), (0, 'Set the target.\n', ''))
        self.assertIn('  - Target: zero flakes in 50 runs\n', self.run_cli('show', 'B2')[1])
        self.assertEqual(
            self.run_cli('detail', 'B2', 'Reproduced on Linux', '--target', 'zero flakes in 100 runs'),
            (0, 'Added the detail and set the target.\n', ''),
        )
        # Flag before positional detail text also works.
        self.assertEqual(
            self.run_cli('detail', 'B1', '--target', 'under 700 ms', 'Measure over 3G'),
            (0, 'Added the detail and set the target.\n', ''),
        )
        self.assertIn('  - Target: under 700 ms\n', self.run_cli('show', 'B1')[1])
        self.assertIn('  - Measure over 3G\n', self.run_cli('show', 'B1')[1])
        # Ordinary --detail "Target: ..." does not override --target and survives replacement.
        self.assertEqual(
            self.run_cli('add', '--agent', 'claude', 'Check host', '--target', 'under 1 s', '--detail', 'Target: Linux test host'),
            (0, 'Added: B3 Check host\n', ''),
        )
        self.assertEqual(self.run_cli('detail', 'B3', '--target', 'under 500 ms'), (0, 'Set the target.\n', ''))
        shown_b3 = self.run_cli('show', 'B3')[1]
        self.assertIn('  - Target: under 500 ms\n', shown_b3)
        self.assertIn('  * Target: Linux test host\n', shown_b3)
        shown = self.run_cli('show', 'B2')[1]
        self.assertIn('  - Target: zero flakes in 100 runs\n', shown)
        self.assertNotIn('50 runs', shown)
        self.assertIn('  - Reproduced on Linux\n', shown)
        # next prints the target for both pick and priority outputs.
        opener = mock.MagicMock()
        read = opener.open.return_value.__enter__.return_value.read
        read.return_value = json.dumps(dict(session='$7', working=[], unknown=[])).encode()
        with mock.patch.object(cli.agent_tab_cli, 'connection', return_value=(opener, mock.sentinel.request)):
            code, out, err = self.run_cli('next')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('- B1 Check 3G stall [target: under 700 ms]\n', out)
        self.assertIn('- B2 Plain item [target: zero flakes in 100 runs]\n', out)
        self.assertIn('- B3 Check host [target: under 500 ms]\n', out)
        self.run_cli('priority', 'B1')
        self.assertEqual(
            self.run_cli('next'),
            (0, 'priority: 1 open priority item(s). Take one of these first:\n'
                '- B1 Check 3G stall [target: under 700 ms]\n', ''),
        )
        # Empty target or missing detail+target fails cleanly.
        for bad in (('add', 'No target', '--target', '  '), ('detail', 'B1'), ('detail', 'B1', '--target', '  ')):
            code, _, err = self.run_cli(*bad)
            self.assertEqual(code, 1, bad)
            self.assertIn('Backlog error', err)


if __name__ == '__main__':
    unittest.main()

"""Backlog <-> GitHub sync (B1459) against a fake GitHub. Nothing here may reach the real gh: setUp replaces
subprocess.run in the module, and the fake fails on any call it does not know."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import contextlib
import io
import json
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import agent_backlog_cli as cli
import backlog
import backlog_github as sync
import paths
from projects import ProjectError

REPO = 'octo/app'
REAL_SEARCH_NAMES = sync._search_names
REAL_ADDRESSES = sync._addresses


class FakeGitHub:
    """Issues and comments of one repository, through the gh api arguments the module sends. A clock gives each change
    its own updated_at, as GitHub does, and comments honor since. `gh auth token` gives a token for the signed-in
    account (me); each api call acts as the account of the token it sends, and must send one."""
    def __init__(self, me='mak-bot'):
        self.me, self.issues, self.comments, self.calls, self.fail = me, {}, {}, [], set()
        self.events, self.tokens = {}, 0
        self.next_id, self.clock, self.hold = 100, 0, False

    def tick(self):
        self.clock += 0 if self.hold else 1
        return f'2026-12-14T{self.clock // 3600:02d}:{self.clock // 60 % 60:02d}:{self.clock % 60:02d}Z'

    def issue(self, number, pr=False, state='open'):
        self.issues[number] = {'number': number, 'state': state, 'state_reason': None, 'updated_at': self.tick(),
                               **({'pull_request': {'merged_at': None}} if pr else {})}
        self.comments[number] = []
        self.events[number] = []

    def comment(self, number, body, who='friend', association='COLLABORATOR'):
        self.next_id += 1
        at = self.tick()
        self.comments[number].append({'id': self.next_id, 'body': body, 'user': {'login': who},
                                      'author_association': association, 'created_at': at, 'updated_at': at})
        self.issues[number]['updated_at'] = at

    def event(self, number, kind, who='friend'):
        self.next_id += 1
        self.events[number].append({'id': self.next_id, 'event': kind, 'actor': {'login': who},
                                    'created_at': self.issues[number]['updated_at']})

    def __call__(self, args, input=None, env=None, **_):
        if args[:1] != ['gh']:
            raise OSError('blocked')  # tmux and the rest fail, as in the agent command's tests
        if args[:3] == ['gh', 'auth', 'token']:
            self.tokens += 1
            if self.me is None:  # gh's answer when no account is signed in
                return SimpleNamespace(returncode=1, stdout='', stderr='no oauth token found for github.com')
            return SimpleNamespace(returncode=0, stdout=f'tok-{self.me}\n', stderr='')
        assert args[:5] == ['gh', 'api', '--hostname', 'github.com', '--method'], args  # never GH_HOST's host
        assert (env or {}).get('GH_TOKEN', '').startswith('tok-'), 'every api call sends the pinned token'
        who = env['GH_TOKEN'][4:]
        method, path = args[5], args[6]
        self.calls.append((method, path, json.loads(input) if input else None))
        if method in self.fail:
            return SimpleNamespace(returncode=1, stdout='', stderr='HTTP 502: bad gateway')
        if 'rate' in self.fail:
            return SimpleNamespace(returncode=1, stdout='', stderr='gh: API rate limit exceeded for user (HTTP 403)')
        if path == 'user':
            return self.ok({'login': who})
        parts = path.split('?')[0].split('/')
        assert parts[:3] == ['repos', *REPO.split('/')], path
        number = int(parts[4])
        if len(parts) == 5 and method == 'GET':
            return self.ok({**self.issues[number], 'comments': len(self.comments[number])})
        if len(parts) == 5 and method == 'PATCH':
            self.issues[number].update(json.loads(input), updated_at=self.tick())
            if self.issues[number]['state'] == 'closed':
                self.event(number, 'closed', who)
            return self.ok(self.issues[number])
        if parts[5] == 'events' and method == 'GET':
            page = int(dict(pair.split('=') for pair in path.split('?')[1].split('&'))['page'])
            done = self.ok(self.events[number][(page - 1) * 100:page * 100])
            if '--include' in args:  # as gh prints it: the status, the headers, a blank line, the body
                last = max(1, -(-len(self.events[number]) // 100))
                link = (f'Link: <https://api.github.com/repositories/1/issues/{number}/events?per_page=100&page={last}>;'
                        ' rel="last"\n' if last > 1 else '')  # \r\n reaches Python as \n in text mode
                done.stdout = f'HTTP/2.0 200 OK\nContent-Type: application/json\n{link}\n' + done.stdout
            return done
        if parts[5] == 'comments' and method == 'GET':
            query = dict(pair.split('=') for pair in path.split('?')[1].split('&'))
            rows = [row for row in self.comments[number] if row['updated_at'] > query.get('since', '')]  # as documented
            page = int(query['page'])
            return self.ok(rows[(page - 1) * 100:page * 100])
        if parts[5] == 'comments' and method == 'POST':
            self.comment(number, json.loads(input)['body'], who, 'OWNER')
            return self.ok(self.comments[number][-1])
        raise AssertionError(f'unexpected gh call {method} {path}')

    @staticmethod
    def ok(value):
        return SimpleNamespace(returncode=0, stdout=json.dumps(value), stderr='')

    def posts(self):
        return [body['body'].split('\n\n<!--')[0] for method, _, body in self.calls if method == 'POST']


class GitHubSyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.github = FakeGitHub()
        self.github.issue(7)
        self.dns = {'github.com': ['140.82.112.3']}  # no test reaches real DNS
        self.search = []  # the DNS search domains
        for patch in (mock.patch.object(paths, 'TETHER', Path(temp.name)),
                      mock.patch.object(sync.subprocess, 'run', self.github),
                      mock.patch.object(sync, '_host_names', return_value=['workbox.corp.example', 'workbox']),
                      mock.patch.object(sync, '_search_names', side_effect=lambda: self.search),
                      mock.patch.object(sync, '_addresses', side_effect=lambda name: self.dns.get(name.rstrip('.'), [])),
                      ):
            patch.start()
            self.addCleanup(patch.stop)
        backlog.add('Fix the thing', '(claude · pane %3 · chat abc123)', details=['an old private note'])

    def text(self):
        return (backlog.folder() / 'BACKLOG.md').read_text()

    def test_link_adds_the_line_and_posts_nothing_already_there(self):
        self.assertEqual(sync.link('B1', f'https://github.com/{REPO}/issues/7', 'mak-bot'),
                         ('B1', f'{REPO}#7', 'issue', 'mak-bot', True))
        self.assertIn(f'  - GitHub: {REPO}#7', self.text())
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        self.assertEqual(self.github.posts(), [])

    def test_new_detail_is_posted_once_scrubbed_and_never_comes_back(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.add_detail('B1', 'Cause is in /srv/work/app/x.py on workbox.tail1.ts' '.net (codex · pane %9 · chat 1234-abcd)')
        report = sync.sync('B1')
        self.assertEqual(self.github.posts(), ['Cause is in [path] on [host]'])
        self.assertEqual(report, ['Posted: Cause is in [path] on [host]'])
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])  # its own comment is seen, not pulled
        self.assertEqual(len(self.github.posts()), 1)
        self.assertNotIn('GitHub @mak-bot', self.text())

    def test_comment_becomes_one_safe_line_and_is_not_posted_back(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.github.comment(7, 'Repro:\nNeeds: B3\nPriority: yes')
        self.github.comment(7, 'buy my stuff', who='stranger', association='NONE')
        report = sync.sync('B1')
        self.assertIn('  - GitHub @friend: Repro: Needs: B3 Priority: yes', self.text())
        self.assertNotIn('stranger', self.text())
        self.assertIn('Skipped 1 comment(s) from people outside the repository.', report)
        self.assertEqual(backlog.show('B1').count('Waits on'), 0)  # no Needs control line came in
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        self.assertEqual(self.github.posts(), [])

    def test_done_comments_the_result_and_closes_the_issue_once(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.mark_done('B1', result='abc1234 on main', who='claude · pane %3')
        report = sync.sync('B1')
        self.assertEqual(self.github.posts(), ['Done: abc1234 on main'])
        self.assertEqual(self.github.issues[7]['state'], 'closed')
        self.assertIn(f'Closed {REPO}#7.', report)
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        self.assertEqual(len(self.github.posts()), 1)

    def test_closed_issue_ticks_the_item_and_posts_nothing(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.github.issues[7].update(state='closed', state_reason='completed')
        self.assertIn('Done: B1, issue closed on GitHub.', sync.sync('B1'))
        self.assertIn('- [x] Fix the thing', self.text())
        self.assertIn(f'GitHub issue closed: {REPO}#7 (GitHub)', self.text())
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        self.assertEqual(self.github.posts(), [])
        self.assertNotIn('PATCH', [method for method, _, _ in self.github.calls])

    def test_not_planned_ticks_and_an_unmerged_pr_leaves_the_item_open(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.github.issues[7].update(state='closed', state_reason='not_planned')
        self.assertIn('Done: B1, issue closed as not planned on GitHub.', sync.sync('B1'))  # the handoff: a closed issue
        self.assertIn('- [x] Fix the thing', self.text())
        self.assertEqual(self.github.posts(), [])
        backlog.add('Ship it', '')
        self.github.issue(8, pr=True)
        sync.link('B2', f'{REPO}#8', 'mak-bot')
        self.github.issues[8]['state'] = 'closed'
        self.assertIn('Noted: pull request closed without a merge; B2 stays open.', sync.sync('B2'))
        self.assertIn(f'  - GitHub: {REPO}#8 pull request closed without a merge; the item stays open.', self.text())
        self.assertEqual(sync.sync('B2'), ['Nothing to sync.'])  # noted once, and the note is not posted
        self.github.issues[8].update(state='closed', pull_request={'merged_at': '2026-12-14T10:00:00Z'})
        self.assertIn('Done: B2, pull request merged on GitHub.', sync.sync('B2'))
        self.assertEqual(self.github.posts(), [])

    def test_done_on_a_pull_request_comments_but_does_not_close(self):
        self.github.issue(8, pr=True)
        sync.link('B1', f'{REPO}#8', 'mak-bot')
        backlog.mark_done('B1', result='merged')
        sync.sync('B1')
        self.assertEqual(self.github.posts(), ['Done: merged'])
        self.assertEqual(self.github.issues[8]['state'], 'open')

    def test_a_stop_after_the_post_does_not_post_again(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.add_detail('B1', 'first finding')
        with mock.patch.object(sync, '_save', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                sync.sync('B1')
        self.assertEqual(self.github.posts(), [])  # the save before the post failed: nothing was sent
        real = sync._save
        calls = []

        def fail_after_post(data):
            calls.append(1)
            if len(calls) == 2:  # the save right after the post
                raise OSError('disk full')
            real(data)
        with mock.patch.object(sync, '_save', side_effect=fail_after_post):
            with self.assertRaises(OSError):
                sync.sync('B1')
        self.assertEqual(self.github.posts(), ['first finding'])
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])  # the marker in its comment says it was sent
        self.assertEqual(self.github.posts(), ['first finding'])

    def test_a_failed_post_keeps_pulled_lines_and_retries_later(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.github.comment(7, 'look at the logs')
        backlog.add_detail('B1', 'found it')
        self.github.fail.add('POST')
        with self.assertRaises(sync.SyncError):
            sync.sync('B1')
        self.assertIn('GitHub @friend: look at the logs', self.text())
        self.github.fail.clear()
        self.assertEqual(sync.sync('B1'), ['Posted: found it'])

    def test_private_text_left_after_the_scrub_is_refused(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.add_detail('B1', 'see x/Users/alex/secret')
        with self.assertRaises(sync.SyncError):
            sync.sync('B1')
        self.assertEqual(self.github.posts(), [])

    def test_scrub_keeps_ordinary_text(self):
        self.assertEqual(sync.scrub('took ~5 min, 50% faster, various /variant fixes'),
                         'took ~5 min, 50% faster, various /variant fixes')
        self.assertEqual(sync.scrub('log at ~/x.log and /srv/tether'), 'log at [path] and [path]')

    def test_dry_run_changes_nothing(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.github.comment(7, 'hello')
        backlog.add_detail('B1', 'a finding')
        before, state = self.text(), sync.load()
        self.assertEqual(sync.sync('B1', dry_run=True),
                         ['Would pull: - GitHub @friend: hello', f'Would post to {REPO}#7 as mak-bot: a finding'])
        self.assertEqual((self.text(), sync.load()), (before, state))
        self.assertEqual(self.github.posts(), [])

    def test_unlinked_or_hand_written_line_syncs_nothing(self):
        backlog.add_detail('B1', 'x')
        with self.assertRaises(backlog.ProjectError):
            sync.sync('B1')
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        sync.unlink('B1')
        self.assertNotIn('GitHub:', self.text())
        self.assertEqual(sync.sync_all(), {})

    def test_archived_item_still_closes_its_issue(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.mark_done('B1', result='done here')
        backlog.archive_done()
        self.assertIn(f'GitHub: {REPO}#7', (backlog.folder() / 'DONE.md').read_text())
        sync.sync('B1')
        self.assertEqual(self.github.issues[7]['state'], 'closed')

    def test_cli_syncs_after_done_and_detail(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        out = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(['detail', 'B1', 'a note']), 0)
            self.assertEqual(cli.main(['done', 'B1', 'fixed']), 0)
        self.assertEqual(self.github.posts(), ['a note', 'Done: fixed'])
        self.assertIn('GitHub: Posted: a note', out.getvalue())

    def test_cli_reports_a_failed_sync_without_failing_the_change(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.github.fail.add('POST')
        err = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(['detail', 'B1', 'a note']), 0)
        self.assertIn('GitHub sync did not finish', err.getvalue())
        self.assertIn('a note', self.text())

    # Review round 1 (B1459).

    def test_linking_a_finished_item_posts_and_closes_nothing(self):
        backlog.mark_done('B1', result='old result')
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.assertEqual(sync.sync('B1', dry_run=True), ['Nothing to sync.'])
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        self.assertEqual((self.github.posts(), self.github.issues[7]['state']), ([], 'open'))

    def test_file_urls_srv_paths_and_host_names_never_leave(self):
        self.assertEqual(sync.scrub('see file:///srv/project/private.log on workbox and build.corp, mirror.internal'),
                         'see [path] on [host] and [host], [host]')
        for line in ('x/srv/a', 'afile:/x', 'x/Users/alex'):
            with self.assertRaises(sync.SyncError, msg=line):
                sync.scrub(line)

    def test_a_note_that_looks_like_a_control_line_is_still_posted(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.add_detail('B1', 'Needs: access to logs')
        backlog.set_target('B1', 'under 30 s')
        sync.sync('B1')
        self.assertEqual(self.github.posts(), ['Needs: access to logs'])

    def test_the_server_syncs_a_browser_save_and_new_comments(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        text = self.text().replace('- [ ] Fix the thing', '- [x] Fix the thing')
        backlog.save(text, backlog.read()['version'])
        self.github.comment(7, 'thanks')
        stop = threading.Event()
        thread = threading.Thread(target=sync.watch, args=(stop, 0.01, 0.05), daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and self.github.issues[7]['state'] != 'closed':
            time.sleep(0.02)
        stop.set()
        thread.join(5)
        self.assertEqual(self.github.issues[7]['state'], 'closed')
        self.assertEqual(self.github.posts(), ['Done: finished'])
        self.assertIn('GitHub @friend: thanks', self.text())

    def test_cli_finds_a_linked_item_by_its_title(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['detail', 'Fix the thing', 'by title']), 0)
            self.assertEqual(cli.main(['done', 'Fix the thing', 'shipped']), 0)
        self.assertEqual(self.github.posts(), ['by title', 'Done: shipped'])

    def test_a_reopen_on_github_is_not_undone(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.mark_done('B1', result='fixed')
        sync.sync('B1')
        self.github.issues[7].update(state='open', state_reason='reopened')
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        self.assertEqual(self.github.issues[7]['state'], 'open')
        self.assertEqual([m for m, _, _ in self.github.calls].count('PATCH'), 1)

    def test_a_failed_tick_is_tried_again(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.github.issues[7].update(state='closed', state_reason='completed')
        with mock.patch.object(backlog, 'mark_done', side_effect=backlog.ProjectError(409, 'busy')):
            self.assertIn('B1 not ticked: busy', sync.sync('B1'))
        self.assertIn('Done: B1, issue closed on GitHub.', sync.sync('B1'))
        self.assertIn('- [x] Fix the thing', self.text())
        self.assertEqual(self.github.posts(), [])

    def test_a_failed_save_after_a_pull_does_not_pull_twice(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.github.comment(7, 'look here')
        with mock.patch.object(sync, '_save', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                sync.sync('B1')
        sync.sync('B1')
        self.assertEqual(self.text().count('GitHub @friend: look here'), 1)

    def test_a_failed_link_can_be_tried_again(self):
        with mock.patch.object(sync, '_add_lines', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.assertEqual(sync.load(), {})
        with mock.patch.object(sync, '_save', side_effect=OSError('stopped')):  # the line lands, the state does not
            with self.assertRaises(OSError):
                sync.link('B1', f'{REPO}#7', 'mak-bot')
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.assertEqual(self.text().count(f'GitHub: {REPO}#7'), 1)
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])

    def test_a_state_left_without_its_line_does_not_strand_the_link(self):
        sync._save({'B1': {'repo': REPO, 'number': 7, 'kind': 'issue', 'login': 'mak-bot', 'sent': [], 'seen': []}})
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.assertIn(f'GitHub: {REPO}#7', self.text())
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])

    def test_comments_past_a_thousand_old_ones_still_arrive_and_recover(self):
        for at in range(1001):
            self.github.comment(7, f'old {at}')
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])  # older than the link
        self.github.comment(7, 'new one')
        backlog.add_detail('B1', 'reply')
        calls = []
        real = sync._save

        def fail_after_post(data):
            calls.append(1)
            if len(calls) == 2:
                raise OSError('disk full')
            real(data)
        with mock.patch.object(sync, '_save', side_effect=fail_after_post), self.assertRaises(OSError):
            sync.sync('B1')
        self.assertIn('GitHub @friend: new one', self.text())
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        self.assertEqual(self.github.posts(), ['reply'])

    def test_an_archived_item_keeps_comments_and_unlinks(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.mark_done('B1', result='done here')
        sync.sync('B1')
        backlog.archive_done()
        self.github.comment(7, 'late thanks')
        sync.sync('B1')
        archive = backlog.folder() / 'DONE.md'
        self.assertIn('GitHub @friend: late thanks', archive.read_text())
        sync.unlink('B1')
        self.assertNotIn(f'GitHub: {REPO}#7', archive.read_text())

    def test_link_without_the_account_only_says_what_it_would_do(self):
        self.assertEqual(sync.link('B1', f'{REPO}#7'), ('B1', f'{REPO}#7', 'issue', 'mak-bot', False))
        self.assertEqual(sync.load(), {})
        self.assertNotIn('GitHub:', self.text())
        with self.assertRaises(ProjectError):
            sync.link('B1', f'{REPO}#7', 'someone-else')
        self.assertEqual(sync.load(), {})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(['github', 'link', 'B1', f'{REPO}#7']), 0)
        self.assertIn('Not linked yet', out.getvalue())
        self.assertIn('as mak-bot', out.getvalue())
        self.assertIn('--as mak-bot', out.getvalue())
        self.assertEqual(sync.load(), {})

    def test_a_different_gh_account_posts_nothing(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.github.me = 'other-account'
        backlog.add_detail('B1', 'a note')
        with self.assertRaisesRegex(sync.SyncError, 'other-account'):
            sync.sync('B1')
        self.assertEqual(self.github.posts(), [])

    def test_ipv6_short_chat_ids_and_configured_names_are_scrubbed(self):
        with mock.patch.object(sync, '_private_patterns', return_value=[re.compile(r'[\w.-]*(?:acme)[\w.-]*', re.I)]):
            self.assertEqual(sync.scrub('db on fd12:3456:789a::1 and fe80::1%eth0 at build.acme.dev'),
                             'db on [address] and [address] at [host]')
        self.assertEqual(sync.scrub('fixed it (somebot · chat ab)'), 'fixed it')
        self.assertEqual(sync.scrub('seen in x · chat ab'), 'seen in x · [chat]')
        self.assertEqual(sync.scrub('at 15:20:30, std::vector and a:b'), 'at 15:20:30, std::vector and a:b')

    def test_a_done_from_github_never_comments_back_even_after_a_failed_save(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.github.issues[7]['state'] = 'closed'
        real, calls = sync._save, []

        def fail_last(data):
            calls.append(1)
            if len(calls) == 2:
                raise OSError('disk full')
            real(data)
        with mock.patch.object(sync, '_save', side_effect=fail_last), self.assertRaises(OSError):
            sync.sync('B1')
        self.assertIn('[x] Fix the thing', self.text())
        sync.sync('B1')
        self.assertEqual(self.github.posts(), [])

    def test_a_close_is_recorded_before_it_is_sent(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.mark_done('B1', result='shipped')
        real, calls = sync._save, []

        def fail_before_close(data):
            calls.append(1)
            if len(calls) == 3:  # after the pull and the Done comment: the save that records the close
                raise OSError('disk full')
            real(data)
        with mock.patch.object(sync, '_save', side_effect=fail_before_close), self.assertRaises(OSError):
            sync.sync('B1')
        self.assertEqual(self.github.issues[7]['state'], 'open')  # not sent
        sync.sync('B1')
        self.assertEqual(self.github.issues[7]['state'], 'closed')
        self.github.issues[7]['state'] = 'open'  # reopened on GitHub
        sync.sync('B1')
        self.assertEqual(self.github.issues[7]['state'], 'open')
        self.assertEqual([c[0] for c in self.github.calls].count('PATCH'), 1)

    def test_a_close_that_timed_out_is_not_sent_again(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.mark_done('B1', result='shipped')
        real = self.github.__call__

        def slow_patch(args, input=None, **kw):
            if args[5:6] == ['PATCH']:
                real(args, input, **kw)
                raise subprocess.TimeoutExpired(args, 30)
            return real(args, input, **kw)
        with mock.patch.object(sync.subprocess, 'run', slow_patch), self.assertRaises(sync.Unsure):
            sync.sync('B1')
        self.github.issues[7]['state'] = 'open'
        sync.sync('B1')
        self.assertEqual([c[0] for c in self.github.calls].count('PATCH'), 1)

    def test_comments_in_the_same_second_as_the_cursor_arrive(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.github.comment(7, 'first')
        sync.sync('B1')
        self.github.hold = True
        self.github.comment(7, 'second, same second')
        sync.sync('B1')
        self.assertIn('GitHub @friend: second, same second', self.text())
        self.assertEqual(self.text().count('GitHub @friend: first'), 1)

    def test_two_identical_lines_post_once(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.add_detail('B1', 'same')
        backlog.add_detail('B1', 'same')
        sync.sync('B1')
        self.assertEqual(self.github.posts(), ['same'])

    def test_the_watch_syncs_again_after_a_change_during_a_sync(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        stop, real, runs = threading.Event(), sync.sync, []

        def sync_and_change(key, **kw):
            runs.append(key)
            if len(runs) == 1:
                backlog.mark_done('B1', result='saved in the browser during the read')
            elif len(runs) >= 2:
                stop.set()
            return real(key, **kw)
        timer = threading.Timer(3, stop.set)  # the old watch never synced again: stop it rather than hang
        timer.start()
        with mock.patch.object(sync, 'sync', side_effect=sync_and_change):
            sync.watch(stop, check=0.01, poll=3600)
        timer.cancel()
        self.assertGreaterEqual(len(runs), 2)
        self.assertEqual(self.github.issues[7]['state'], 'closed')

    def test_a_rate_limit_stops_the_pass_and_pauses(self):
        backlog.add('Second thing')
        self.github.issue(8)
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        sync.link('B2', f'{REPO}#8', 'mak-bot')
        self.github.fail.add('rate')
        real, runs, clock = sync.sync, [], [100.0]
        # Poll is 10 s, pause starts at 60 s (to 160.0) then doubles to 120 s (to 280.0): 130/159 and 220 stay paused.
        ticks = [100.0, 130.0, 159.0, 160.0, 220.0]

        class ClockStop:
            def wait(self, _):
                if not ticks:
                    return True
                clock[0] = ticks.pop(0)
                return False

        def counted(key, **kw):
            runs.append((clock[0], key))
            return real(key, **kw)
        with mock.patch.object(sync, 'sync', side_effect=counted), \
                mock.patch.object(sync.time, 'monotonic', side_effect=lambda: clock[0]), \
                mock.patch.object(sync.audit, '_warn'):
            sync.watch(ClockStop(), check=1, poll=10)
        self.assertEqual(runs, [(100.0, 'B1'), (160.0, 'B1')])
        self.assertIsInstance(sync.sync_all()['B1'], list)
        self.assertNotIn('B2', sync.sync_all())



    # B1496: the round-3 findings of B1459.

    def patch_fails(self, applied):
        real = self.github.__call__

        def patch(args, input=None, **kw):
            if args[5:6] == ['PATCH']:
                if applied:
                    real(args, input, **kw)
                return SimpleNamespace(returncode=1, stdout='', stderr='HTTP 502: bad gateway')
            return real(args, input, **kw)
        return mock.patch.object(sync.subprocess, 'run', patch)

    def patches(self):
        return [c for c in self.github.calls if c[0] == 'PATCH']

    def test_a_timed_out_close_that_did_not_land_is_sent_again(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.mark_done('B1', result='shipped')
        real = self.github.__call__

        def lost_patch(args, input=None, **kw):
            if args[5:6] == ['PATCH']:
                raise subprocess.TimeoutExpired(args, 30)  # never reached GitHub
            return real(args, input, **kw)
        with mock.patch.object(sync.subprocess, 'run', lost_patch), self.assertRaises(sync.Unsure):
            sync.sync('B1')
        self.assertIn('closing', sync.load()['B1'])  # pending, not closed
        self.assertEqual(sync.sync('B1', dry_run=True), [f'Would close {REPO}#7 as completed.'])
        self.assertEqual(sync.sync('B1'), [f'Closed {REPO}#7.'])
        self.assertEqual(self.github.issues[7]['state'], 'closed')
        self.assertNotIn('closing', sync.load()['B1'])
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        self.assertEqual(len(self.patches()), 1)

    def test_a_502_after_the_close_landed_keeps_a_later_reopen(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.mark_done('B1', result='shipped')
        with self.patch_fails(applied=True), self.assertRaises(sync.SyncError):
            sync.sync('B1')
        self.github.issues[7].update(state='open', state_reason='reopened', updated_at=self.github.tick())
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        self.assertEqual(self.github.issues[7]['state'], 'open')
        self.assertEqual(len(self.patches()), 1)
        self.assertNotIn('closing', sync.load()['B1'])

    def test_a_refused_close_is_sent_again(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.mark_done('B1', result='shipped')
        with self.patch_fails(applied=False), self.assertRaises(sync.SyncError):
            sync.sync('B1')
        self.assertEqual(self.github.issues[7]['state'], 'open')
        self.assertEqual(sync.sync('B1'), [f'Closed {REPO}#7.'])
        self.assertEqual(self.github.posts(), ['Done: shipped'])

    def test_an_account_switch_during_a_sync_still_posts_as_the_linked_account(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.add_detail('B1', 'first note')
        backlog.add_detail('B1', 'second note')
        real, posts = self.github.__call__, []

        def switch(args, input=None, **kw):
            done = real(args, input, **kw)
            if args[5:6] == ['POST']:
                posts.append(1)
                self.github.me = 'other-account'  # gh auth switch between two posts
            return done
        tokens = self.github.tokens
        with mock.patch.object(sync.subprocess, 'run', switch):
            sync.sync('B1')
        self.assertEqual(len(posts), 2)
        self.assertEqual({c['user']['login'] for c in self.github.comments[7]}, {'mak-bot'})
        self.assertEqual(self.github.tokens - tokens, 1)  # one token for the whole sync
        backlog.add_detail('B1', 'third note')
        with self.assertRaisesRegex(sync.SyncError, 'other-account'):
            sync.sync('B1')  # the next sync reads the new token and refuses
        self.assertEqual(len(self.github.posts()), 2)

    def test_no_gh_sign_in_refuses_without_quoting_its_output(self):
        self.github.me = None
        with self.assertRaises(sync.SyncError) as ctx:
            sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.assertIn('not signed in', str(ctx.exception))
        self.assertNotIn('no oauth token found for github.com', str(ctx.exception))
        secret_out, secret_err = 'DISTINCTIVE_GH_STDOUT_VALUE', 'DISTINCTIVE_GH_STDERR_VALUE'
        for result in (
            SimpleNamespace(returncode=1, stdout=secret_out, stderr=secret_err),
            SimpleNamespace(returncode=0, stdout=f'{secret_out} extra', stderr=secret_err),
        ):
            with mock.patch.object(sync.subprocess, 'run', return_value=result):
                with self.assertRaises(sync.SyncError) as ctx:
                    sync.link('B1', f'{REPO}#7', 'mak-bot')
            message = str(ctx.exception)
            self.assertIn('not signed in', message)
            self.assertNotIn(secret_out, message)
            self.assertNotIn(secret_err, message)
        self.assertEqual(sync.load(), {})

    def test_short_chat_ids_and_private_hosts_on_any_domain_are_scrubbed(self):
        self.assertEqual(sync.scrub('see chat a1 and chat x-y, chat 7'), 'see [chat] and [chat], [chat]')
        self.assertEqual(sync.scrub('the chat app and chat tab'), 'the chat app and chat tab')
        self.dns.update({'build.mycorp.dev': ['10.0.3.4'], 'vpn.example.org': ['100.101.2.3'],
                         'api.example.org': ['93.184.215.14']})
        self.assertEqual(sync.scrub('build.mycorp.dev and vpn.example.org, not api.example.org or github.com/x'),
                         '[host] and [host], not api.example.org or github.com/x')
        self.assertEqual(sync.scrub('fixed in backlog_github.py'), 'fixed in backlog_github.py')  # no address
        self.search = ['acme.lan2.io']
        self.assertEqual(sync.scrub('on db1.acme.lan2.io'), 'on [host]')

    def test_a_host_dns_does_not_answer_in_time_refuses_the_post(self):
        stop = threading.Event()
        self.addCleanup(stop.set)
        with mock.patch.object(sync, 'DNS_WAIT', 0.2), \
                mock.patch.object(sync, '_addresses', side_effect=lambda name: stop.wait(5) and []):
            with self.assertRaisesRegex(sync.Unsure, 'Nothing was posted'):
                sync.scrub('on slow.mycorp.dev')

    # B1496 round 1 of its review.

    def test_long_chat_ids_go_whole(self):
        long_id = 'a1b2' * 30
        self.assertEqual(sync.scrub(f'tab · chat {long_id}xyz and chat {long_id}x'), 'tab · [chat] and [chat]')

    def test_names_are_looked_up_each_time_after_user_at_and_with_one_label(self):
        self.dns['build.mycorp.dev'] = ['93.184.215.14']
        self.assertEqual(sync.scrub('on build.mycorp.dev'), 'on build.mycorp.dev')
        self.dns['build.mycorp.dev'] = ['10.0.3.4']  # moved to a private address: no stale public answer
        self.assertEqual(sync.scrub('on build.mycorp.dev'), 'on [host]')
        self.search = ['corp.test']  # one label is asked only under the search domains
        self.dns.update({'ip-10-0-0-5.corp.test': ['10.0.0.5'], 'devhost.corp.test': ['192.168.1.9']})
        self.assertEqual(sync.scrub('ssh me@devhost or ip-10-0-0-5, see B1496 and 0x10'),
                         'ssh me@[host] or [host], see B1496 and 0x10')

    def test_a_close_and_reopen_before_a_lost_close_does_not_settle_it(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.github.hold = True  # all in one second
        self.github.issues[7].update(state='closed', updated_at=self.github.tick())
        self.github.event(7, 'closed', 'mak-bot')
        self.github.issues[7].update(state='open', state_reason='reopened')
        self.github.event(7, 'reopened')
        backlog.mark_done('B1', result='shipped')
        real = self.github.__call__

        def lost_patch(args, input=None, **kw):
            if args[5:6] == ['PATCH']:
                raise subprocess.TimeoutExpired(args, 30)  # never reached GitHub
            return real(args, input, **kw)
        with mock.patch.object(sync.subprocess, 'run', lost_patch), self.assertRaises(sync.Unsure):
            sync.sync('B1')
        self.assertEqual(sync.sync('B1'), [f'Closed {REPO}#7.'])
        self.assertEqual(self.github.issues[7]['state'], 'closed')

    def test_a_link_reads_only_the_last_comment_page(self):
        for _ in range(5001):
            self.github.next_id += 1
            self.github.comments[7].append({'id': self.github.next_id, 'body': 'x', 'user': {'login': 'friend'},
                                            'author_association': 'COLLABORATOR', 'created_at': 'a', 'updated_at': 'a'})
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.assertEqual(sync.load()['B1']['after'], self.github.next_id)
        self.assertEqual([c[1].split('&page=')[1] for c in self.github.calls if 'comments' in c[1]], ['51'])

    # B1496 round 2 of its review.

    def test_a_dns_failure_refuses_and_only_a_no_such_name_passes(self):
        def fails(code):
            def lookup(name, *_):
                raise socket.gaierror(code, 'x')
            return mock.patch.object(sync.socket, 'getaddrinfo', lookup)
        with mock.patch.object(sync, '_addresses', REAL_ADDRESSES):
            with fails(socket.EAI_AGAIN), self.assertRaisesRegex(sync.Unsure, 'Nothing was posted'):
                sync.scrub('on build.mycorp.dev')
            with fails(socket.EAI_FAIL), self.assertRaises(sync.Unsure):
                sync.scrub('on build.mycorp.dev')
            with fails(socket.EAI_NONAME):
                self.assertEqual(sync.scrub('on build.mycorp.dev'), 'on build.mycorp.dev')

    def test_internationalized_host_names_are_checked(self):
        self.search = ['corp.test']
        self.dns.update({'bücher.mycorp.dev': ['10.0.0.7'], 'büro-7.corp.test': ['10.0.0.8']})
        self.assertEqual(sync.scrub('on Bücher.mycorp.dev and büro-7'), 'on [host] and [host]')

    def test_plain_words_never_reach_dns(self):
        asked, self.search = [], ['corp.test']
        with mock.patch.object(sync, '_addresses', side_effect=lambda name: asked.append(name) or []):
            sync.scrub('the two-way sync posts Fixed notes for café owners, see x.py, B1496 and me@box')
        self.assertEqual(sorted(asked), ['b1496.corp.test.', 'box.corp.test.', 'x.py.', 'x.py.corp.test.'])

    def test_a_comment_deleted_during_the_link_keeps_the_boundary(self):
        for n in range(101):
            self.github.comment(7, f'old {n}')
        real = self.github.__call__

        def delete_after_count(args, input=None, **kw):
            done = real(args, input, **kw)
            if args[5:7] == ['GET', f'repos/{REPO}/issues/7']:
                self.github.comments[7].pop(0)  # deleted after GitHub counted 101
            return done
        with mock.patch.object(sync.subprocess, 'run', delete_after_count):
            sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.assertEqual(sync.load()['B1']['after'], self.github.comments[7][-1]['id'])
        sync.sync('B1')
        self.assertNotIn('GitHub @friend', self.text())

    def test_a_long_event_history_still_closes(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        for _ in range(6000):
            self.github.event(7, 'labeled')
        backlog.mark_done('B1', result='shipped')
        real = self.github.__call__

        def lost_patch(args, input=None, **kw):
            if args[5:6] == ['PATCH']:
                raise subprocess.TimeoutExpired(args, 30)
            return real(args, input, **kw)
        with mock.patch.object(sync.subprocess, 'run', lost_patch), self.assertRaises(sync.Unsure):
            sync.sync('B1')
        self.assertEqual(sync.sync('B1'), [f'Closed {REPO}#7.'])
        self.assertEqual(self.github.issues[7]['state'], 'closed')
        pages = [c[1].split('&page=')[1] for c in self.github.calls if '/events' in c[1]]
        self.assertLessEqual(len(pages), 9)  # page 1 for the Link header, the last page and one past it, per read
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])

    def test_a_long_event_history_keeps_a_reopen_after_a_close_that_landed(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        for _ in range(6000):
            self.github.event(7, 'labeled')
        backlog.mark_done('B1', result='shipped')
        with self.patch_fails(applied=True), self.assertRaises(sync.SyncError):
            sync.sync('B1')
        self.github.issues[7].update(state='open', state_reason='reopened', updated_at=self.github.tick())
        self.github.event(7, 'reopened')
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        self.assertEqual(len(self.patches()), 1)

    # B1496 round 3 of its review.

    def test_ssh_targets_are_checked(self):
        self.search = ['corp.test']
        self.dns['buildhost.corp.test'] = ['10.0.0.9']
        self.assertEqual(sync.scrub('reproduce with ssh buildhost, then scp -P 22 buildhost:x .'),
                         'reproduce with ssh [host], then scp -P 22 [host]:x .')
        self.assertEqual(sync.scrub('the buildhost word alone is prose'), 'the buildhost word alone is prose')

    def test_a_close_by_someone_else_after_the_mark_does_not_settle_a_lost_close(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        for _ in range(99):
            self.github.event(7, 'labeled')
        backlog.mark_done('B1', result='shipped')
        real = self.github.__call__

        def lost_patch(args, input=None, **kw):
            if args[5:6] == ['PATCH']:  # someone closes and reopens, filling a new page, and our close is lost
                self.github.event(7, 'closed', 'friend')
                self.github.event(7, 'reopened', 'friend')
                raise subprocess.TimeoutExpired(args, 30)
            return real(args, input, **kw)
        with mock.patch.object(sync.subprocess, 'run', lost_patch), self.assertRaises(sync.Unsure):
            sync.sync('B1')
        self.assertEqual(sync.sync('B1'), [f'Closed {REPO}#7.'])
        self.assertEqual(self.github.issues[7]['state'], 'closed')

    def test_events_added_after_the_last_page_was_named_are_read(self):
        for _ in range(100):
            self.github.event(7, 'labeled')
        real = self.github.__call__

        def grow(args, input=None, **kw):
            done = real(args, input, **kw)
            if '--include' in args:
                self.github.event(7, 'labeled')  # page 2 appears after page 1 named page 1 the last
            return done
        with mock.patch.object(sync.subprocess, 'run', grow):
            self.assertEqual(sync._newest_event(REPO, 7, None, 'tok-mak-bot'), self.github.next_id)

    def test_search_domains_come_from_resolv_conf(self):
        conf = '# x\nsearch ap-south-1.compute.internal tailx.ts' '.net\nnameserver 127.0.0.53\ndomain acme.lan2.io\n'
        with mock.patch.object(sync, '_read', return_value=conf), \
                mock.patch.object(sync, '_search_names', REAL_SEARCH_NAMES):
            self.assertEqual(sync._search_names(), ['acme.lan2.io', 'ap-south-1.compute.internal', 'tailx.ts' '.net'])
            found = sync._search_domains()
        self.assertEqual([bool(p.search('on db1.acme.lan2.io')) for p in found], [True, False, False])
        self.assertFalse(any(p.search('acme.lan2.iox and 127.0.0.53') for p in found))

    def test_a_comment_in_the_links_own_second_is_pulled(self):
        self.github.comment(7, 'old talk')
        self.github.hold = True  # the link and the next comment share one second
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        self.github.comment(7, 'same second')
        sync.sync('B1')
        self.assertIn('GitHub @friend: same second', self.text())
        self.assertNotIn('old talk', self.text())
        self.assertEqual(sync.load()['B1']['after'], 101)

    # B1497: ssh argv scrubbing without DNS, prose off DNS, and accepted lost-close limit.

    def test_ssh_options_and_targets_are_scrubbed_without_dns(self):
        asked, self.search = [], ['corp.test']
        cases = [
            ('ssh -L 8080:localhost:80 buildhost', 'ssh -L 8080:localhost:80 [host]'),
            ('ssh -p 22 -i ~/.ssh/id_ed25519 -o StrictHostKeyChecking=no buildhost',
             'ssh -p 22 -i [path] -o StrictHostKeyChecking=no [host]'),
            ('ssh -p22 -fNL 8080:localhost:80 buildhost', 'ssh -p22 -fNL 8080:localhost:80 [host]'),
            ('ssh -t buildhost uptime', 'ssh -t [host] uptime'),
            ('ssh -J bastion buildhost', 'ssh -J [host] [host]'),
            ('ssh -- buildhost', 'ssh -- [host]'),
            ('run `ssh buildhost` then exit', 'run `ssh [host]` then exit'),
            ('sftp -P 2222 user@buildhost:x', 'sftp -P 2222 user@[host]:x'),
            ('mosh --port 60001 buildhost', 'mosh --port 60001 [host]'),
            ('rsync -avz -e "ssh -p 22" . buildhost:/srv/app', 'rsync -avz -e "ssh -p 22" . [host]:[path]'),
            ('ssh 10.0.0.5', 'ssh [address]'),
        ]
        with mock.patch.object(sync, '_addresses', side_effect=lambda name: asked.append(name) or []):
            for raw, expected in cases:
                self.assertEqual(sync.scrub(raw), expected, raw)
        self.assertEqual(asked, [])

    def test_prose_after_ssh_never_reaches_dns(self):
        asked, self.search = [], ['corp.test']
        lines = [
            'ssh authentication for customers',
            'SSH authentication for customers',
            'the ssh config and my ssh keys',
            'ssh tunnel drops on sleep',
            'over ssh, it works',
            'ssh-keygen -t rsa',
        ]
        with mock.patch.object(sync, '_addresses', side_effect=lambda name: asked.append(name) or []):
            for line in lines:
                self.assertEqual(sync.scrub(line), line, line)
        self.assertEqual(asked, [])
        # Prose after ssh still uses the existing word rules for host-shaped tokens only.
        self.dns['build.mycorp.dev'] = ['10.0.3.4']
        with mock.patch.object(sync, '_addresses',
                               side_effect=lambda name: asked.append(name) or self.dns.get(name.rstrip('.'), [])):
            self.assertEqual(sync.scrub('ssh authentication for build.mycorp.dev'),
                             'ssh authentication for [host]')
        self.assertEqual(sorted(asked), ['build.mycorp.dev.', 'build.mycorp.dev.corp.test.'])

    def test_a_linked_login_close_and_reopen_after_the_mark_keeps_the_reopen(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.mark_done('B1', result='shipped')
        real = self.github.__call__

        def lost_patch(args, input=None, **kw):
            if args[5:6] == ['PATCH']:  # linked account manually closed and reopened in the timeout window
                self.github.event(7, 'closed', 'mak-bot')
                self.github.event(7, 'reopened', 'mak-bot')
                raise subprocess.TimeoutExpired(args, 30)
            return real(args, input, **kw)
        with mock.patch.object(sync.subprocess, 'run', lost_patch), self.assertRaises(sync.Unsure):
            sync.sync('B1')
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        self.assertEqual(self.github.issues[7]['state'], 'open')
        self.assertEqual(len(self.patches()), 0)

    # B1497 review round 1.

    def test_a_delayed_close_followed_by_a_reopen_during_retry_does_not_reclose(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.mark_done('B1', result='shipped')
        real = self.github.__call__

        def lost_patch(args, input=None, **kw):
            if args[5:6] == ['PATCH']:
                raise subprocess.TimeoutExpired(args, 30)  # in-flight, delayed on GitHub
            return real(args, input, **kw)
        with mock.patch.object(sync.subprocess, 'run', lost_patch), self.assertRaises(sync.Unsure):
            sync.sync('B1')
        self.assertIn('closing', sync.load()['B1'])
        backlog.add_detail('B1', 'follow-up note')
        delayed_landed = []

        def delayed_during_retry(args, input=None, **kw):
            done = real(args, input, **kw)
            # While the retry posts the new note, the timed-out PATCH finally lands and a teammate reopens.
            if args[5:6] == ['POST'] and not delayed_landed:
                delayed_landed.append(1)
                self.github.event(7, 'closed', 'mak-bot')
                self.github.event(7, 'reopened', 'friend')
                self.github.issues[7].update(state='open', state_reason='reopened', updated_at=self.github.tick())
            return done
        with mock.patch.object(sync.subprocess, 'run', delayed_during_retry):
            self.assertEqual(sync.sync('B1'), ['Posted: follow-up note'])
        self.assertEqual(self.github.issues[7]['state'], 'open')
        self.assertEqual(len(self.patches()), 0)
        self.assertNotIn('closing', sync.load()['B1'])
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])

        # When a retry does resend, it uses that same single event read to establish the next pending mark.
        backlog.add('Second close')
        self.github.issue(8)
        sync.link('B2', f'{REPO}#8', 'mak-bot')
        backlog.mark_done('B2', result='shipped')
        with mock.patch.object(sync.subprocess, 'run', lost_patch), self.assertRaises(sync.Unsure):
            sync.sync('B2')
        self.github.event(8, 'labeled')
        expected_mark = self.github.next_id
        before_events = sum(1 for _, path, _ in self.github.calls if '/issues/8/events' in path)
        with mock.patch.object(sync.subprocess, 'run', lost_patch), self.assertRaises(sync.Unsure):
            sync.sync('B2')
        after_events = sum(1 for _, path, _ in self.github.calls if '/issues/8/events' in path)
        self.assertEqual(after_events - before_events, 1)  # one event read, not reconcile + _newest_event
        self.assertEqual(sync.load()['B2']['closing'], expected_mark)

    def test_event_recovery_counts_events_above_mark_not_empty_pages(self):
        # 4,900 events above mark (49 full pages + 1 empty tail page) with no close must not refuse.
        for _ in range(4900):
            self.github.event(7, 'labeled')
        self.assertEqual(sync._closed_after(REPO, 7, 0, 'mak-bot', None, 'tok-mak-bot'),
                         ('open', self.github.next_id))
        # 5,000 events above mark with the matching close as the oldest event (page 1) must find it.
        self.github.issue(8)
        self.github.event(8, 'closed', 'mak-bot')
        for _ in range(4999):
            self.github.event(8, 'labeled')
        self.assertEqual(sync._closed_after(REPO, 8, 0, 'mak-bot', None, 'tok-mak-bot'),
                         ('closed', self.github.next_id))
        # Exactly 5,000 events above a nonzero mark (50 older events before it) with no close must succeed.
        self.github.issue(10)
        for _ in range(50):
            self.github.event(10, 'labeled')
        mark = self.github.next_id
        for _ in range(5000):
            self.github.event(10, 'labeled')
        self.assertEqual(sync._closed_after(REPO, 10, mark, 'mak-bot', None, 'tok-mak-bot'),
                         ('open', self.github.next_id))
        # 5,001 events above mark with no matching close exceeds the limit and refuses.
        self.github.issue(9)
        for _ in range(5001):
            self.github.event(9, 'labeled')
        with self.assertRaisesRegex(sync.SyncError, 'more than 5000 events.*The close remains pending'):
            sync._closed_after(REPO, 9, 0, 'mak-bot', None, 'tok-mak-bot')

    # B1497 review round 2.

    def test_a_delayed_close_during_multi_page_recovery_defers_and_keeps_reopen(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        for _ in range(150):
            self.github.event(7, 'labeled')
        mark = self.github.next_id
        backlog.mark_done('B1', result='shipped')
        real = self.github.__call__

        def lost_patch(args, input=None, **kw):
            if args[5:6] == ['PATCH']:
                raise subprocess.TimeoutExpired(args, 30)  # delayed in flight
            return real(args, input, **kw)
        with mock.patch.object(sync.subprocess, 'run', lost_patch), self.assertRaises(sync.Unsure):
            sync.sync('B1')
        self.assertEqual(sync.load()['B1']['closing'], mark)
        # Push events onto page 3 so recovery reads page 3 (tail) and then fetches older page 2.
        for _ in range(101):
            self.github.event(7, 'labeled')
        checked = self.github.next_id
        injected = []

        def land_while_reading_older_page(args, input=None, **kw):
            done = real(args, input, **kw)
            if args[5:6] == ['GET'] and 'events?per_page=100&page=2' in args[6] and not injected:
                injected.append(1)
                self.github.event(7, 'closed', 'mak-bot')
                self.github.event(7, 'reopened', 'friend')
                self.github.issues[7].update(state='open', state_reason='reopened', updated_at=self.github.tick())
            return done
        with mock.patch.object(sync.subprocess, 'run', land_while_reading_older_page):
            report = sync.sync('B1')
        self.assertTrue(any('Deferred closing' in line for line in report), report)
        self.assertEqual(len(self.patches()), 0)
        self.assertEqual(self.github.issues[7]['state'], 'open')
        self.assertEqual(sync.load()['B1']['closing'], checked)  # newest fully checked event ID persisted on deferral
        # Next sync sees the delayed close on the tail, clears pending, and leaves the reopen standing.
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        self.assertEqual(len(self.patches()), 0)
        self.assertEqual(self.github.issues[7]['state'], 'open')
        self.assertNotIn('closing', sync.load()['B1'])

    def test_tail_growth_guard_excludes_initial_full_page(self):
        for _ in range(100):
            self.github.event(7, 'labeled')
        real = self.github.__call__

        def add_on_first_read(number, count):
            added = []

            def run(args, input=None, **kw):
                done = real(args, input, **kw)
                if '--include' in args and not added:
                    added.append(1)
                    for _ in range(count):
                        self.github.event(number, 'labeled')
                return done
            return run
        # 100 existing events + exactly 5,000 added after page 1 must succeed.
        with mock.patch.object(sync.subprocess, 'run', add_on_first_read(7, 5000)):
            self.assertEqual(sync._newest_event(REPO, 7, None, 'tok-mak-bot'), self.github.next_id)
        # 100 existing events + 5,001 added after page 1 exceeds the limit and refuses.
        self.github.issue(8)
        for _ in range(100):
            self.github.event(8, 'labeled')
        with mock.patch.object(sync.subprocess, 'run', add_on_first_read(8, 5001)), \
                self.assertRaisesRegex(sync.SyncError, 'got more than 5000 events.*The close remains pending'):
            sync._newest_event(REPO, 8, None, 'tok-mak-bot')

    def test_recovery_refusal_after_pull_and_post_says_close_remains_pending(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        backlog.mark_done('B1', result='shipped')
        real = self.github.__call__

        def lost_patch(args, input=None, **kw):
            if args[5:6] == ['PATCH']:
                raise subprocess.TimeoutExpired(args, 30)
            return real(args, input, **kw)
        with mock.patch.object(sync.subprocess, 'run', lost_patch), self.assertRaises(sync.Unsure):
            sync.sync('B1')
        self.github.comment(7, 'pulled before refusal')
        backlog.add_detail('B1', 'posted before refusal')
        for _ in range(5001):
            self.github.event(7, 'labeled')
        with self.assertRaises(sync.SyncError) as ctx:
            sync.sync('B1')
        self.assertIn('The close remains pending.', str(ctx.exception))
        self.assertNotIn('Nothing was synced', str(ctx.exception))
        self.assertIn('GitHub @friend: pulled before refusal', self.text())
        self.assertIn('posted before refusal', self.github.posts())
        self.assertIn('closing', sync.load()['B1'])

    # B1497 review round 3 (finding 1).

    def test_backticked_ssh_commands_with_remote_args_are_scrubbed_without_dns(self):
        asked, self.search = [], ['corp.test']
        cases = [
            ('`ssh buildhost uptime`', '`ssh [host] uptime`'),
            ('run `cd app && ssh buildhost uptime` to check', 'run `cd app && ssh [host] uptime` to check'),
            ('``ssh buildhost uptime``', '``ssh [host] uptime``'),
            ('`ssh buildhost uptime` and ssh authentication for customers',
             '`ssh [host] uptime` and ssh authentication for customers'),
        ]
        with mock.patch.object(sync, '_addresses', side_effect=lambda name: asked.append(name) or []):
            for raw, expected in cases:
                self.assertEqual(sync.scrub(raw), expected, raw)
        self.assertEqual(asked, [])

    def test_comma_separated_jump_lists_and_proxyjump_options_are_scrubbed_without_dns(self):
        asked, self.search = [], ['corp.test']
        cases = [
            ('ssh -J bastion,relay buildhost', 'ssh -J [host],[host] [host]'),
            ('ssh -J alice@bastion:2222,bob@relay buildhost', 'ssh -J alice@[host]:2222,bob@[host] [host]'),
            ('ssh -o ProxyJump=bastion,relay buildhost', 'ssh -o ProxyJump=[host],[host] [host]'),
            ('ssh -o "ProxyJump bastion,relay" buildhost', 'ssh -o "ProxyJump [host],[host]" [host]'),
            ('ssh -o HostName=buildhost myalias', 'ssh -o HostName=[host] [host]'),
            ('scp -J bastion,relay user@buildhost:x .', 'scp -J [host],[host] user@[host]:x .'),
            ('scp -o ProxyJump=bastion,relay user@buildhost:x .',
             'scp -o ProxyJump=[host],[host] user@[host]:x .'),
            ('rsync -avz -e "ssh -J bastion,relay" user@buildhost:/srv/app .',
             'rsync -avz -e "ssh -J [host],[host]" user@[host]:[path] .'),
            ('rsync -avz user@buildhost:a,b .', 'rsync -avz user@[host]:a,b .'),
        ]
        with mock.patch.object(sync, '_addresses', side_effect=lambda name: asked.append(name) or []):
            for raw, expected in cases:
                self.assertEqual(sync.scrub(raw), expected, raw)
        self.assertEqual(asked, [])

    # B1497 coordinator probe of scrub forms.

    def test_fenced_ssh_commands_are_scrubbed_without_dns(self):
        asked, self.search = [], ['corp.test']
        cases = [
            ('```\nssh buildhost uptime\n```', '```\nssh [host] uptime\n```'),
            ('```bash\nssh buildhost uptime\n```\nssh authentication for customers is broken',
             '```bash\nssh [host] uptime\n```\nssh authentication for customers is broken'),
            ('~~~\nssh buildhost uptime\n~~~', '~~~\nssh [host] uptime\n~~~'),
            ('ran ssh buildhost to check', 'ran ssh buildhost to check'),
            ('ssh authentication for customers is broken', 'ssh authentication for customers is broken'),
        ]
        with mock.patch.object(sync, '_addresses', side_effect=lambda name: asked.append(name) or []):
            for raw, expected in cases:
                self.assertEqual(sync.scrub(raw), expected, raw)
        self.assertEqual(asked, [])

    def test_remote_scheme_urls_are_scrubbed_without_dns(self):
        asked, self.search = [], ['corp.test']
        cases = [
            ('open ssh://buildhost:22/ now', 'open ssh://[host]:22/ now'),
            ('sftp://alice@buildhost/pub/file', 'sftp://alice@[host]/pub/file'),
            ('scp://buildhost/pub/file', 'scp://[host]/pub/file'),
            ('git+ssh://git@buildhost:2222/team/repo', 'git+ssh://git@[host]:2222/team/repo'),
            ('rsync://buildhost:873/module', 'rsync://[host]:873/module'),
            ('ssh://10.0.0.5:22/', 'ssh://[address]/'),
        ]
        with mock.patch.object(sync, '_addresses', side_effect=lambda name: asked.append(name) or []):
            for raw, expected in cases:
                self.assertEqual(sync.scrub(raw), expected, raw)
        self.assertEqual(asked, [])

    def test_scp_style_git_remotes_are_scrubbed_without_dns(self):
        asked, self.search = [], ['corp.test']
        with mock.patch.object(sync, '_addresses', side_effect=lambda name: asked.append(name) or []):
            self.assertEqual(sync.scrub('git clone git@buildhost:team/repo'), 'git clone git@[host]:team/repo')
            self.assertEqual(sync.scrub('pull from alice@buildhost:/srv/app'), 'pull from alice@[host]:[path]')
            self.assertEqual(asked, [])
            self.assertEqual(sync.scrub('git clone git@buildhost:team/repo.git'),
                             'git clone git@[host]:team/repo.git')
            self.assertNotIn('buildhost.corp.test.', asked)
            self.assertEqual(sync.scrub('contact alice@example.com: see notes'),
                             'contact alice@example.com: see notes')

    # B1498: leftovers from B1497 Codex round 3 (findings 2, 3, 4).

    def test_deferred_close_persists_checked_event_id_and_recovers_past_limit(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        for _ in range(50):
            self.github.event(7, 'labeled')
        mark = self.github.next_id
        backlog.mark_done('B1', result='shipped')
        real = self.github.__call__

        def lost_patch(args, input=None, **kw):
            if args[5:6] == ['PATCH']:
                raise subprocess.TimeoutExpired(args, 30)
            return real(args, input, **kw)
        with mock.patch.object(sync.subprocess, 'run', lost_patch), self.assertRaises(sync.Unsure):
            sync.sync('B1')
        self.assertEqual(sync.load()['B1']['closing'], mark)
        # Exactly 5,000 events above mark (50 older + 5,000 newer = 5,050 events across 51 pages).
        for _ in range(5000):
            self.github.event(7, 'labeled')
        checked = self.github.next_id
        injected = []

        def add_label_during_older_page(args, input=None, **kw):
            done = real(args, input, **kw)
            if args[5:6] == ['GET'] and 'events?per_page=100&page=50' in args[6] and not injected:
                injected.append(1)
                self.github.event(7, 'labeled')  # 5,001st event above original mark
            return done
        with mock.patch.object(sync.subprocess, 'run', add_label_during_older_page):
            report = sync.sync('B1')
        self.assertTrue(any('Deferred closing' in line for line in report), report)
        self.assertEqual(len(self.patches()), 0)
        self.assertEqual(sync.load()['B1']['closing'], checked)
        # Next recovery starts from checked (only 1 event above it) and closes instead of refusing at 5,001.
        self.assertEqual(sync.sync('B1'), [f'Closed {REPO}#7.'])
        self.assertEqual(self.github.issues[7]['state'], 'closed')
        self.assertNotIn('closing', sync.load()['B1'])

    def test_comment_growth_guard_counts_real_additions(self):
        def add_comments(number, count, who='friend', association='COLLABORATOR'):
            at = self.github.tick()
            for _ in range(count):
                self.github.next_id += 1
                self.github.comments[number].append({
                    'id': self.github.next_id, 'body': 'x', 'user': {'login': who},
                    'author_association': association, 'created_at': at, 'updated_at': at,
                })
            self.github.issues[number]['updated_at'] = at

        def link_with_growth(item_id, issue_num, existing, added, deleted=0):
            self.github.issue(issue_num)
            if existing:
                add_comments(issue_num, existing)
            real, grew = self.github.__call__, []

            def grow_after_issue(args, input=None, **kw):
                done = real(args, input, **kw)
                if args[5:7] == ['GET', f'repos/{REPO}/issues/{issue_num}'] and not grew:
                    grew.append(1)
                    if deleted:
                        del self.github.comments[issue_num][:deleted]
                    add_comments(issue_num, added)
                return done
            with mock.patch.object(sync.subprocess, 'run', grow_after_issue):
                return sync.link(item_id, f'{REPO}#{issue_num}', 'mak-bot')

        # 0 existing + 5,000 added during linking passes and the next sync succeeds without refusing.
        link_with_growth('B1', 7, 0, 5000)
        self.assertEqual(sync.load()['B1']['after'], self.github.next_id)
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        self.github.comment(7, 'after zero-base link')
        self.assertEqual(sync.sync('B1'), ['Pulled: - GitHub @friend: after zero-base link'])
        # 100 existing + 4,900 added during linking passes and syncs cleanly.
        backlog.add('Second')
        link_with_growth('B2', 8, 100, 4900)
        self.assertEqual(sync.load()['B2']['after'], self.github.next_id)
        self.assertEqual(sync.sync('B2'), ['Nothing to sync.'])
        # 100 existing + 5,000 added during linking passes, syncs cleanly, and pulls later comments.
        backlog.add('Third')
        link_with_growth('B3', 9, 100, 5000)
        self.assertEqual(sync.load()['B3']['after'], self.github.next_id)
        self.assertEqual(sync.sync('B3'), ['Nothing to sync.'])
        self.github.comment(9, 'after hundred-base link')
        self.assertEqual(sync.sync('B3'), ['Pulled: - GitHub @friend: after hundred-base link'])
        # 100 existing + 5,001 added during linking exceeds the limit and refuses.
        backlog.add('Fourth')
        with self.assertRaisesRegex(sync.SyncError, 'got more than 5000 comments.*Nothing was linked'):
            link_with_growth('B4', 10, 100, 5001)
        self.assertNotIn('B4', sync.load())
        # Partial initial page: 50 existing + 5,000 added passes and syncs; 50 existing + 5,001 added refuses.
        backlog.add('Fifth')
        link_with_growth('B5', 11, 50, 5000)
        self.assertEqual(sync.load()['B5']['after'], self.github.next_id)
        self.assertEqual(sync.sync('B5'), ['Nothing to sync.'])
        backlog.add('Sixth')
        with self.assertRaisesRegex(sync.SyncError, 'got more than 5000 comments.*Nothing was linked'):
            link_with_growth('B6', 12, 50, 5001)
        self.assertNotIn('B6', sync.load())
        # Net-growth limit (B1498): deleting 1 and adding 5,001 has net growth 5,000 (passes); adding 5,002 refuses.
        backlog.add('Seventh')
        link_with_growth('B7', 13, 100, 5001, deleted=1)
        self.assertEqual(sync.load()['B7']['after'], self.github.next_id)
        self.assertEqual(sync.sync('B7'), ['Nothing to sync.'])
        backlog.add('Eighth')
        with self.assertRaisesRegex(sync.SyncError, 'got more than 5000 comments.*Nothing was linked'):
            link_with_growth('B8', 14, 100, 5002, deleted=1)
        self.assertNotIn('B8', sync.load())
        # Post-link _comments growth boundary with pre-link comments present: 5,000 new passes, 5,001 refuses.
        backlog.add('Ninth')
        link_with_growth('B9', 15, 100, 5000)
        add_comments(15, 5000, who='stranger', association='NONE')
        self.assertEqual(sync.sync('B9'), ['Skipped 5000 comment(s) from people outside the repository.'])
        backlog.add('Tenth')
        link_with_growth('B10', 16, 100, 5000)
        add_comments(16, 5001, who='stranger', association='NONE')
        with self.assertRaisesRegex(sync.SyncError, 'has more than 5000 new comments.*Nothing was synced'):
            sync.sync('B10')

    # B1498 review round 2.

    def test_second_retry_after_deferral_rechecks_tail_and_keeps_reopen(self):
        for issue_num, item_id, existing, added, defer_page in (
            (7, 'B1', 150, 101, 2),
            (8, 'B2', 50, 5000, 50),
        ):
            with self.subTest(added=added):
                if issue_num != 7:
                    backlog.add(f'Item {issue_num}')
                    self.github.issue(issue_num)
                sync.link(item_id, f'{REPO}#{issue_num}', 'mak-bot')
                for _ in range(existing):
                    self.github.event(issue_num, 'labeled')
                backlog.mark_done(item_id, result='shipped')
                real = self.github.__call__

                def lost_patch(args, input=None, **kw):
                    if args[5:6] == ['PATCH']:
                        raise subprocess.TimeoutExpired(args, 30)  # delayed in flight
                    return real(args, input, **kw)
                with mock.patch.object(sync.subprocess, 'run', lost_patch), self.assertRaises(sync.Unsure):
                    sync.sync(item_id)
                for _ in range(added):
                    self.github.event(issue_num, 'labeled')
                checked = self.github.next_id
                first_injected = []

                def label_during_older_page(args, input=None, **kw):
                    done = real(args, input, **kw)
                    if (args[5:6] == ['GET']
                            and f'/issues/{issue_num}/events?per_page=100&page={defer_page}' in args[6]
                            and not first_injected):
                        first_injected.append(1)
                        self.github.event(issue_num, 'labeled')
                    return done
                with mock.patch.object(sync.subprocess, 'run', label_during_older_page):
                    report = sync.sync(item_id)
                self.assertTrue(any('Deferred closing' in line for line in report), report)
                self.assertEqual(sync.load()[item_id]['closing'], checked)
                # Second retry: mark is now on the newest page, so no older pages are fetched.
                # Delayed close + reopen land during the tail read; recovery must still recheck and defer.
                last_page = -(-len(self.github.events[issue_num]) // 100)
                after_label = self.github.next_id
                second_injected = []

                def close_and_reopen_during_tail_read(args, input=None, **kw):
                    done = real(args, input, **kw)
                    if (args[5:6] == ['GET']
                            and f'/issues/{issue_num}/events?per_page=100&page={last_page}' in args[6]
                            and not second_injected):
                        second_injected.append(1)
                        self.github.event(issue_num, 'closed', 'mak-bot')
                        self.github.event(issue_num, 'reopened', 'friend')
                        self.github.issues[issue_num].update(
                            state='open', state_reason='reopened', updated_at=self.github.tick())
                    return done
                patches_before = len(self.patches())
                with mock.patch.object(sync.subprocess, 'run', close_and_reopen_during_tail_read):
                    report = sync.sync(item_id)
                self.assertTrue(any('Deferred closing' in line for line in report), report)
                self.assertEqual(len(self.patches()), patches_before)
                self.assertEqual(self.github.issues[issue_num]['state'], 'open')
                self.assertEqual(sync.load()[item_id]['closing'], after_label)
                # Third retry sees the delayed close on the tail, clears pending, and keeps the reopen.
                self.assertEqual(sync.sync(item_id), ['Nothing to sync.'])
                self.assertEqual(len(self.patches()), patches_before)
                self.assertEqual(self.github.issues[issue_num]['state'], 'open')
                self.assertNotIn('closing', sync.load()[item_id])

    # B1498 final polish (Codex round 2 findings).

    def test_retry_after_timed_out_close_ignores_seen_comments_in_overlap(self):
        sync.link('B1', f'{REPO}#7', 'mak-bot')
        at = self.github.tick()
        for _ in range(5000):
            self.github.next_id += 1
            self.github.comments[7].append({
                'id': self.github.next_id, 'body': 'x', 'user': {'login': 'stranger'},
                'author_association': 'NONE', 'created_at': at, 'updated_at': at,
            })
        self.github.issues[7]['updated_at'] = at
        backlog.mark_done('B1', result='shipped')
        real = self.github.__call__

        def lost_patch(args, input=None, **kw):
            if args[5:6] == ['PATCH']:
                raise subprocess.TimeoutExpired(args, 30)
            return real(args, input, **kw)
        with mock.patch.object(sync.subprocess, 'run', lost_patch), self.assertRaises(sync.Unsure):
            sync.sync('B1')
        self.assertIn('closing', sync.load()['B1'])
        self.assertEqual(len(self.github.comments[7]), 5001)  # 5,000 post-link comments + Done comment
        # Retry sees all 5,001 comments in the 60 s overlap; all are already in seen, so recovery must close.
        self.assertEqual(sync.sync('B1'), [f'Closed {REPO}#7.'])
        self.assertEqual(self.github.issues[7]['state'], 'closed')
        self.assertNotIn('closing', sync.load()['B1'])
        # Malformed comment rows still count toward the growth limit even when seen/after are provided.
        bad_run = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps([{'bad': 1}] * 100), stderr=''))
        with self.assertRaisesRegex(sync.SyncError, 'has more than 5000 new comments.*Nothing was synced'):
            sync._comments(REPO, 7, None, bad_run, token='tok-mak-bot', after=999999, seen={1, 2})

    def test_step_back_from_empty_comment_page_preserves_deletion_credit(self):
        def add_comments(number, count):
            at = self.github.tick()
            for _ in range(count):
                self.github.next_id += 1
                self.github.comments[number].append({
                    'id': self.github.next_id, 'body': 'x', 'user': {'login': 'friend'},
                    'author_association': 'COLLABORATOR', 'created_at': at, 'updated_at': at,
                })
            self.github.issues[number]['updated_at'] = at

        def link_after_step_back(item_id, issue_num, added):
            self.github.issue(issue_num)
            add_comments(issue_num, 101)
            real, deleted, grew = self.github.__call__, [], []

            def mutate(args, input=None, **kw):
                done = real(args, input, **kw)
                if args[5:7] == ['GET', f'repos/{REPO}/issues/{issue_num}'] and not deleted:
                    deleted.append(1)
                    self.github.comments[issue_num].pop(0)  # page 2 becomes empty -> step back to page 1
                elif (args[5:6] == ['GET']
                      and f'/issues/{issue_num}/comments?per_page=100&page=1' in args[6]
                      and deleted and not grew):
                    grew.append(1)
                    add_comments(issue_num, added)
                return done
            with mock.patch.object(sync.subprocess, 'run', mutate):
                return sync.link(item_id, f'{REPO}#{issue_num}', 'mak-bot')

        # 101 existing, delete 1, empty page 2 -> step back to page 1, then add 5,001 -> net growth 5,000 passes.
        link_after_step_back('B1', 7, 5001)
        self.assertEqual(sync.load()['B1']['after'], self.github.next_id)
        self.assertEqual(sync.sync('B1'), ['Nothing to sync.'])
        # Same setup with 5,002 added -> net growth 5,001 refuses.
        backlog.add('Second')
        with self.assertRaisesRegex(sync.SyncError, 'got more than 5000 comments.*Nothing was linked'):
            link_after_step_back('B2', 8, 5002)
        self.assertNotIn('B2', sync.load())


if __name__ == '__main__':
    unittest.main()

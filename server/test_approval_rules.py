import unittest_isolated  # noqa: F401
from http.client import HTTPMessage
import io
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

import approval
import approval_rules
import command_auto
import file_lock
import paths


def make_handler(method='GET', path=approval_rules.PATH, body=None, headers=None):
    handler = Mock()
    handler.command = method
    handler.path = path
    msg = HTTPMessage()
    msg['Host'] = '127.0.0.1:8765'
    msg['Origin'] = 'http://127.0.0.1:8765'
    raw = b''
    if body is not None:
        raw = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode('utf-8')
        msg['Content-Length'] = str(len(raw))
    if headers:
        for key, value in headers.items():
            if key in msg:
                del msg[key]
            msg[key] = value
    handler.headers = msg
    handler.rfile = io.BytesIO(raw)
    handler.responses = []

    def respond(status, payload):
        handler.responses.append((status, payload))

    handler.respond.side_effect = respond
    return handler


class ApprovalRulesFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.command_dir = self.root / 'command'
        self.store_file = self.command_dir / 'approval_rules.json'
        self.enterContext(patch.object(paths, 'CONFIG', self.root))
        self.enterContext(patch.object(file_lock, '_SKIP', set()))
        self.enterContext(patch.object(file_lock, '_WARNED', set()))
        approval_rules.OBSERVER.reset()
        self.addCleanup(approval_rules.OBSERVER.reset)

    def last_response(self, handler):
        self.assertEqual(len(handler.responses), 1)
        return handler.responses[0]


class DefaultOffTests(ApprovalRulesFixture):
    def test_off_by_default_and_reads_do_not_create_store(self):
        self.assertFalse(self.command_dir.exists())
        state = approval_rules.load_state()
        self.assertEqual(state, {'enabled': False, 'rules': []})
        self.assertFalse(self.command_dir.exists())

        result = approval_rules.evaluate('tether', 'Bash', 'git status')
        self.assertFalse(result['matched'])
        self.assertIn('disabled', result['reason'].lower())
        self.assertFalse(self.command_dir.exists())

    def test_get_returns_default_off_state_with_reserved_note(self):
        handler = make_handler('GET')
        approval_rules.get(handler)
        status, payload = self.last_response(handler)
        self.assertEqual(status, 200)
        self.assertEqual(payload['enabled'], False)
        self.assertEqual(payload['rules'], [])
        self.assertEqual(payload['reserved_note'], approval_rules.RESERVED_NOTE)
        self.assertFalse(self.command_dir.exists())

    def test_handles_path_matching(self):
        self.assertTrue(approval_rules.handles('/mobile/api/approval-rules'))
        self.assertTrue(approval_rules.handles('/mobile/api/approval-rules?view=1'))
        self.assertFalse(approval_rules.handles('/mobile/api/approval-rules/extra'))
        self.assertFalse(approval_rules.handles('/mobile/api/passkeys'))
        self.assertFalse(approval_rules.handles(None))

    def test_rules_do_not_match_while_globally_disabled(self):
        approval_rules.add_rule('tether', 'Bash', 'git status', 'Yes')
        state = approval_rules.load_state()
        self.assertFalse(state['enabled'])
        self.assertEqual(len(state['rules']), 1)

        result = approval_rules.evaluate('tether', 'Bash', 'git status')
        self.assertFalse(result['matched'])
        self.assertIn('disabled', result['reason'].lower())


class ReservedActionBlocklistTests(ApprovalRulesFixture):
    RESERVED_CASES = (
        # Destructive delete
        ('destructive delete', 'rm -rf /tmp/build'),
        ('destructive delete', 'rm -fr ./dist'),
        ('destructive delete', 'rm -Rf /var/tmp/x'),
        ('destructive delete', 'rm -r -f ./out'),
        ('destructive delete', 'rm -f -r ./out'),
        ('destructive delete', 'rm -r ./out'),
        ('destructive delete', 'rm -R ./out'),
        ('destructive delete', 'rm --recursive ./out'),
        ('destructive delete', 'rm -f ./out'),
        ('destructive delete', 'rm --force ./out'),
        ('destructive delete', 'rm -vf ./out'),
        ('destructive delete', 'rm -rv ./out'),
        ('destructive delete', 'rm --recursive --force ./out'),
        ('destructive delete', 'RM -RF /tmp/x'),
        ('destructive delete', "'rm' -rf /tmp/x"),
        ('destructive delete', r'r\m -rf /tmp/x'),
        ('destructive delete', 'find . -name "*.tmp" -delete'),
        ('destructive delete', 'find /tmp/build -delete'),
        ('destructive delete', 'shred -u secret.pem'),
        ('destructive delete', 'mkfs /dev/sdb'),
        ('destructive delete', 'mkfs.ext4 /dev/sdb1'),
        ('destructive delete', 'dd if=/dev/zero of=/dev/sda'),
        ('destructive delete', 'dd bs=4M if=disk.img of=/dev/sdb'),
        ('destructive delete', 'dd of=/dev/sda'),
        ('destructive delete', 'dd bs=1M of=disk.img'),
        # Force-push / destructive git
        ('force-push', 'git push --force origin main'),
        ('force-push', "git push --push-option='a&b' --force origin main"),
        ('force-push', "git push --push-option='a&b' --force"),
        ('force-push', "git push --$'force' origin main"),
        ('force-push', 'git push --fo${_}rce origin main'),
        ('force-push', 'git push -f'),
        ('force-push', 'git push origin main -f'),
        ('force-push', 'git push --force-with-lease origin feat'),
        ('force-push', 'git push --delete origin feat'),
        ('force-push', 'git push -d origin feat'),
        ('force-push', 'git push --mirror origin'),
        ('force-push', 'git push --prune origin'),
        ('force-push', 'git push origin :feat'),
        ('force-push', 'git push origin +main'),
        ('force-push', 'git reset --hard'),
        ('force-push', 'git reset --hard HEAD~2'),
        ('force-push', 'git clean -f'),
        ('force-push', 'git clean -xfd'),
        ('force-push', 'git clean --force'),
        ('force-push', 'git branch -D feature-branch'),
        ('force-push', 'git checkout -f main'),
        ('force-push', 'git checkout --force main'),
        ('force-push', 'git checkout -- file.py'),
        ('force-push', 'git checkout HEAD -- file.py'),
        ('force-push', 'git restore file.py'),
        ('force-push', 'git stash drop'),
        ('force-push', 'git stash clear'),
        # Destructive database migration
        ('database migration', 'psql -c "DROP TABLE users;"'),
        ('database migration', 'drop table sessions'),
        ('database migration', 'DROP DATABASE production'),
        ('database migration', 'DROP SCHEMA public CASCADE'),
        ('database migration', 'truncate table audit_logs'),
        ('database migration', 'TRUNCATE users'),
        ('database migration', 'psql -c "TRUNCATE users;"'),
        ('database migration', 'ALTER TABLE users DROP COLUMN email'),
        ('database migration', 'php artisan migrate --force'),
        ('database migration', 'npx prisma migrate deploy --force'),
        # Spending / billing / payment
        ('billing', 'stripe charges create --amount 1000'),
        ('billing', 'mcp__stripe__charge'),
        ('billing', 'gcloud billing accounts list'),
        ('billing', 'aws route53domains purchase --domain example.com'),
        ('billing', 'curl -X POST https://shop.example/checkout'),
        ('billing', 'checkout --plan pro'),
        # Public release / publish
        ('publish', 'npm publish'),
        ('publish', 'npm publish --access public'),
        ('publish', 'pnpm publish --no-git-checks'),
        ('publish', 'yarn publish --access public'),
        ('publish', 'cargo publish'),
        ('publish', 'twine upload dist/*'),
        ('publish', 'gh release create v1.0.0'),
        ('publish', 'git tag v1.0.0 && git push origin v1.0.0'),
        ('publish', 'git tag -a v2.0.0 -m release; git push --tags'),
        ('publish', 'git push --tags'),
        ('publish', 'git push origin --follow-tags'),
        # Sending messages as user
        ('message', 'sendmail user@example.com < mail.txt'),
        ('message', 'gh pr comment 42 --body "LGTM"'),
        ('message', 'gh issue comment 99 --body "Done"'),
        ('message', 'slack chat post --channel general "hello"'),
        ('message', 'mcp__slack__post_message'),
        ('message', 'teams send --to alice "deployment done"'),
    )

    BENIGN_CASES = (
        'git status',
        'git diff --stat',
        'git push origin feature-branch',
        'git push -u origin feature-branch',
        'git clean -n',
        'git reset HEAD file.py',
        'git branch -d merged-branch',
        'git checkout main',
        'git checkout -b fix/typo',
        'git -C /repo --no-pager checkout main',
        'git --git-dir=/tmp/r/.git --work-tree=/tmp/r -p checkout feat',
        'git stash list',
        'git tag -l',
        'rm temp.txt',
        'pytest -v server/test_approval_rules.py',
        'python3 -m unittest test_approval_rules -v',
        'npm test',
        'npm run build',
        'pnpm install',
        'gh pr view 42',
        'gh release list',
        'alembic upgrade head',
        'rg add server/',
    )

    def test_all_agents_md_reserved_categories_are_blocked(self):
        for category, cmd in self.RESERVED_CASES:
            with self.subTest(category=category, cmd=cmd):
                reserved, reason = approval_rules.is_reserved_action(cmd)
                self.assertTrue(reserved, f'Expected reserved for {cmd!r}')
                self.assertTrue(reason)

    def test_benign_commands_are_not_flagged_as_reserved(self):
        for cmd in self.BENIGN_CASES:
            with self.subTest(cmd=cmd):
                reserved, reason = approval_rules.is_reserved_action(cmd)
                self.assertFalse(reserved, f'Unexpected reserved for {cmd!r}: {reason}')
                self.assertEqual(reason, '')

    def test_refuses_creating_rule_for_any_reserved_action(self):
        for category, cmd in self.RESERVED_CASES:
            with self.subTest(category=category, cmd=cmd):
                with self.assertRaises(ValueError):
                    approval_rules.add_rule('tether', 'Bash', cmd, 'Yes')
        self.assertEqual(approval_rules.load_state()['rules'], [])

    def test_evaluate_blocks_reserved_prompt_even_with_broad_matching_rule(self):
        state = {
            'enabled': True,
            'rules': [
                {
                    'id': 'rule-git-push',
                    'project': 'tether',
                    'tool': 'Bash',
                    'pattern': 'git push *',
                    'choice': 'Yes',
                    'enabled': True,
                    'created_at': 1700000000,
                    'hits': 0,
                },
                {
                    'id': 'rule-npm',
                    'project': 'tether',
                    'tool': 'Bash',
                    'pattern': 'npm *',
                    'choice': 'Yes',
                    'enabled': True,
                    'created_at': 1700000000,
                    'hits': 0,
                },
                {
                    'id': 'rule-gh',
                    'project': 'tether',
                    'tool': 'Bash',
                    'pattern': 'gh *',
                    'choice': 'Yes',
                    'enabled': True,
                    'created_at': 1700000000,
                    'hits': 0,
                },
                {
                    'id': 'rule-curl',
                    'project': 'tether',
                    'tool': 'Bash',
                    'pattern': 'curl *',
                    'choice': 'Yes',
                    'enabled': True,
                    'created_at': 1700000000,
                    'hits': 0,
                },
            ],
        }
        # Benign matches still work
        self.assertTrue(approval_rules.evaluate('tether', 'Bash', 'git push origin feat', state=state)['matched'])
        self.assertTrue(approval_rules.evaluate('tether', 'Bash', 'npm test', state=state)['matched'])
        self.assertTrue(approval_rules.evaluate('tether', 'Bash', 'gh pr view 10', state=state)['matched'])
        self.assertTrue(approval_rules.evaluate('tether', 'Bash', 'curl http://localhost:8000', state=state)['matched'])

        # Reserved actions are strictly blocked even though the broad rules would otherwise match
        for cmd in (
            'git push --force origin main',
            "git push --push-option='a&b' --force origin main",
            "git push --$'force' origin main",
            'git push --fo${_}rce origin main',
            'git push -f origin main',
            'git push --delete origin feat',
            'git push --tags',
            'npm publish',
            'gh release create v1.0',
            'gh pr comment 10 --body hi',
            'curl -X POST https://api.example/checkout',
            'curl -X POST https://api.stripe.com/v1/charges',
        ):
            with self.subTest(cmd=cmd):
                res = approval_rules.evaluate('tether', 'Bash', cmd, state=state)
                self.assertFalse(res['matched'])
                self.assertIn('reserved action', res['reason'].lower())

    def test_reserved_mcp_tool_name_is_blocked_on_add_and_evaluate(self):
        with self.assertRaises(ValueError):
            approval_rules.add_rule('tether', 'mcp__stripe__charge', 'amount*', 'Yes')
        state = {
            'enabled': True,
            'rules': [{
                'id': 'rule-mcp-stripe',
                'project': 'tether',
                'tool': 'mcp__stripe__charge',
                'pattern': 'amount*',
                'choice': 'Yes',
                'enabled': True,
                'created_at': 1700000000,
                'hits': 0,
            }],
        }
        res = approval_rules.evaluate('tether', 'mcp__stripe__charge', 'amount=500', state=state)
        self.assertFalse(res['matched'])
        self.assertIn('reserved action', res['reason'].lower())

    def test_git_checkout_linear_time_no_redos(self):
        adversarial = 'git' + ' -a' * 80 + ' x'
        start = time.thread_time()
        reserved, reason = approval_rules.is_reserved_action(adversarial)
        elapsed_ms = (time.thread_time() - start) * 1000.0
        self.assertFalse(reserved, reason)
        self.assertLess(elapsed_ms, 50.0, f'Expected <50ms, took {elapsed_ms:.2f}ms')

        # Also verify linear time on repeated valid global flags
        adversarial_valid_opts = 'git' + ' -C /tmp' * 80 + ' checkout main'
        start = time.thread_time()
        reserved2, reason2 = approval_rules.is_reserved_action(adversarial_valid_opts)
        elapsed_ms2 = (time.thread_time() - start) * 1000.0
        self.assertFalse(reserved2, reason2)
        self.assertLess(elapsed_ms2, 50.0, f'Expected <50ms, took {elapsed_ms2:.2f}ms')

        # Direct unit checks of _is_benign_git_checkout
        self.assertTrue(approval_rules._is_benign_git_checkout(['git', 'checkout', 'main']))
        self.assertTrue(approval_rules._is_benign_git_checkout(
            ['git', '-C', '/repo', '-c', 'k=v', '--git-dir=/tmp/g', '--work-tree=/tmp/w', '-p', '--no-pager', 'checkout', 'main']
        ))
        self.assertFalse(approval_rules._is_benign_git_checkout(['git', 'checkout', '-f', 'main']))
        self.assertFalse(approval_rules._is_benign_git_checkout(['git', 'checkout', '--force', 'main']))
        self.assertFalse(approval_rules._is_benign_git_checkout(['git', 'checkout', '--', 'file.py']))
        self.assertFalse(approval_rules._is_benign_git_checkout(['git'] + ['-a'] * 80 + ['x']))


class ValidationTests(ApprovalRulesFixture):
    def test_bare_wildcards_refused_for_all_tools(self):
        bad_patterns = (
            '*', '**', '***', '* *', '**/*', '/*', '.*', '*.*', '?', '???', '?*', '*?',
            '[a-z]*', '[!0]*', 'a*', '[unclosed', 'bad]bracket', '', '   ', 'a' * 201,
            'git status\nrm -rf /', 'git\tstatus',
        )
        for tool in ('Bash', 'Edit', 'Write', 'Read', 'WebFetch', 'MCP'):
            for pattern in bad_patterns:
                with self.subTest(tool=tool, pattern=pattern):
                    with self.assertRaises(ValueError):
                        approval_rules.add_rule('tether', tool, pattern, 'Yes')

    def test_leading_wildcard_refused_for_all_shell_tools_but_safe_file_globs_allowed_for_file_tools(self):
        for shell_tool in ('Bash', 'bash', 'exec_command', 'shell', 'run_command'):
            for pattern in ('*status', '*.py', '?s', '[g]it status'):
                with self.subTest(tool=shell_tool, pattern=pattern):
                    with self.assertRaises(ValueError):
                        approval_rules.add_rule('tether', shell_tool, pattern, 'Yes')
        for tool in ('Read', 'Edit', 'Write'):
            rule = approval_rules.add_rule('tether', tool, '*.py', 'Allow once')
            self.assertEqual(rule['pattern'], '*.py')

    def test_broad_rm_rules_refused_in_validate_pattern(self):
        for shell_tool in ('Bash', 'exec_command', 'shell', 'run_command'):
            for bad_rm in ('rm', 'rm *', 'rm **/*', 'rm -*', 'rm /*', 'rm ./*', 'rm *.tmp', 'rm*', '/bin/rm *'):
                with self.subTest(tool=shell_tool, pattern=bad_rm):
                    with self.assertRaises(ValueError):
                        approval_rules.validate_pattern(bad_rm, tool=shell_tool)
        self.assertEqual(approval_rules.validate_pattern('rm temp.txt', tool='Bash'), 'rm temp.txt')

    def test_tool_choice_project_and_schema_validation(self):
        for tool in (*approval_rules.KNOWN_TOOLS, 'mcp__github:list-issues', 'Custom_Tool-1'):
            rule = approval_rules.add_rule('tether', tool, 'safe_prefix', 'Allow once')
            self.assertEqual(set(rule), {'id', 'project', 'tool', 'pattern', 'choice', 'enabled', 'created_at', 'hits'})
            self.assertIs(type(rule['enabled']), bool)
            self.assertIs(type(rule['created_at']), int)
            self.assertIs(type(rule['hits']), int)
            self.assertEqual(rule['hits'], 0)

        for bad_tool in ('', 'Bash\n', 'a' * 41, 'bad tool', 'bad/tool', 'bad*tool', 123, None):
            with self.subTest(bad_tool=bad_tool):
                with self.assertRaises(ValueError):
                    approval_rules.add_rule('tether', bad_tool, 'git status', 'Yes')

        for bad_choice in ('', '   ', 'x' * 41, 'Yes\nNo', None, 1):
            with self.subTest(bad_choice=bad_choice):
                with self.assertRaises(ValueError):
                    approval_rules.add_rule('tether', 'Bash', 'git status', bad_choice)

        for bad_project in ('', '   ', 'p' * 201, 'proj\nname', None):
            with self.subTest(bad_project=bad_project):
                with self.assertRaises(ValueError):
                    approval_rules.add_rule(bad_project, 'Bash', 'git status', 'Yes')


class EvaluationTests(ApprovalRulesFixture):
    def _state(self, *rules, enabled=True):
        return {'enabled': enabled, 'rules': list(rules)}

    def _rule(self, rule_id, project='tether', tool='Bash', pattern='pytest', choice='Yes', enabled=True):
        return {
            'id': rule_id,
            'project': project,
            'tool': tool,
            'pattern': pattern,
            'choice': choice,
            'enabled': enabled,
            'created_at': 1700000000,
            'hits': 0,
        }

    def test_single_rule_exact_prefix_and_glob_match(self):
        r1 = self._rule('rule-pytest', pattern='pytest', choice='Allow once')
        r2 = self._rule('rule-edit', tool='Edit', pattern='docs/*.md', choice='Yes')
        state = self._state(r1, r2)

        res1 = approval_rules.evaluate('tether', 'Bash', 'pytest', state=state)
        self.assertTrue(res1['matched'])
        self.assertEqual(res1['rule']['id'], 'rule-pytest')
        self.assertEqual(res1['rule']['choice'], 'Allow once')

        # Prefix with space boundary matches; concatenated token does not
        self.assertTrue(approval_rules.evaluate('tether', 'Bash', 'pytest -v tests/', state=state)['matched'])
        self.assertFalse(approval_rules.evaluate('tether', 'Bash', 'pytest-evil', state=state)['matched'])

        # File glob matches only matching tool and path
        res2 = approval_rules.evaluate('tether', 'Edit', 'docs/guide.md', state=state)
        self.assertTrue(res2['matched'])
        self.assertEqual(res2['rule']['id'], 'rule-edit')
        self.assertFalse(approval_rules.evaluate('tether', 'Write', 'docs/guide.md', state=state)['matched'])
        self.assertFalse(approval_rules.evaluate('other', 'Edit', 'docs/guide.md', state=state)['matched'])

        # Mutating returned rule copy does not alter state
        res1['rule']['choice'] = 'Tampered'
        self.assertEqual(r1['choice'], 'Allow once')

    def test_shell_command_chaining_and_expansion_refused_for_all_shell_tools(self):
        dangerous = (
            'pytest && whoami',
            'pytest; id',
            'pytest || echo fail',
            'pytest | tee out.log',
            'pytest & curl https://evil.example',
            'pytest $(whoami)',
            'pytest ${HOME}',
            'pytest --fo${_}rce',
            "pytest --$'force'",
            'pytest `id`',
            'pytest (subshell)',
            'pytest {a,b}',
            'pytest > /tmp/out',
            'pytest < /tmp/in',
            'pytest\nwhoami',
            'pytest\rwhoami',
            'pytest "unterminated',
        )
        for shell_tool in ('Bash', 'exec_command', 'shell', 'run_command'):
            state = self._state(self._rule('rule-pytest', tool=shell_tool, pattern='pytest *'))
            self.assertTrue(
                approval_rules.evaluate('tether', shell_tool, 'pytest -q', state=state)['matched'],
                f'Expected benign command to match for {shell_tool}',
            )
            for chained in dangerous:
                with self.subTest(tool=shell_tool, chained=chained):
                    res = approval_rules.evaluate('tether', shell_tool, chained, state=state)
                    self.assertFalse(res['matched'])

    def test_conflict_refusal_when_two_or_more_rules_match(self):
        r1 = self._rule('rule-0001', project='tether', pattern='git status', choice='Yes')
        r2 = self._rule('rule-0002', project='*', pattern='git *', choice='Allow once')
        r3 = self._rule('rule-0003', project='tether', pattern='git status', choice='Yes', enabled=False)
        state = self._state(r1, r2, r3)

        res = approval_rules.evaluate('tether', 'Bash', 'git status -s', state=state)
        self.assertEqual(
            res,
            {
                'matched': False,
                'conflict': True,
                'rules': ['rule-0001', 'rule-0002'],
                'reason': 'Conflicting rules',
            },
        )

        # Even identical choices must conflict and refuse to act
        same_choice = self._state(
            self._rule('rule-a', pattern='pytest', choice='Yes'),
            self._rule('rule-b', pattern='pytest *', choice='Yes'),
        )
        res_same = approval_rules.evaluate('tether', 'Bash', 'pytest -q', state=same_choice)
        self.assertFalse(res_same['matched'])
        self.assertTrue(res_same['conflict'])
        self.assertEqual(res_same['rules'], ['rule-a', 'rule-b'])
        self.assertEqual(res_same['reason'], 'Conflicting rules')

        # Disabling one resolves the conflict cleanly
        r2['enabled'] = False
        resolved = approval_rules.evaluate('tether', 'Bash', 'git status -s', state=state)
        self.assertTrue(resolved['matched'])
        self.assertEqual(resolved['rule']['id'], 'rule-0001')

    def test_unverified_screen_is_always_refused(self):
        state = self._state(self._rule('rule-0001', pattern='git status'))
        self.assertTrue(approval_rules.evaluate('tether', 'Bash', 'git status', screen_verified=True, state=state)['matched'])

        for bad_verified in (False, None, 0, 1, 'true'):
            with self.subTest(screen_verified=bad_verified):
                res = approval_rules.evaluate('tether', 'Bash', 'git status', screen_verified=bad_verified, state=state)
                self.assertFalse(res['matched'])
                self.assertIn('not verified', res['reason'].lower())

    def test_tampered_disk_rule_with_bare_wildcard_or_reserved_action_never_matches(self):
        self.command_dir.mkdir(mode=0o700, parents=True)
        tampered = {
            'enabled': True,
            'rules': [
                self._rule('rule-wild', pattern='*'),
                self._rule('rule-rm', pattern='rm -rf *'),
            ],
        }
        self.store_file.write_text(json.dumps(tampered), encoding='utf-8')

        self.assertFalse(approval_rules.evaluate('tether', 'Bash', 'git status')['matched'])
        self.assertFalse(approval_rules.evaluate('tether', 'Bash', 'rm -rf /tmp/x')['matched'])
        # Also verify direct in-memory state injection is defended
        self.assertFalse(approval_rules.evaluate('tether', 'Bash', 'git status', state=tampered)['matched'])

    def test_corrupt_store_fails_closed(self):
        self.command_dir.mkdir(mode=0o700, parents=True)
        self.store_file.write_text('{not valid json', encoding='utf-8')
        res = approval_rules.evaluate('tether', 'Bash', 'git status')
        self.assertFalse(res['matched'])
        self.assertIn('could not be read', res['reason'].lower())

    def test_record_hit_increments_and_persists(self):
        rule = approval_rules.add_rule('tether', 'Bash', 'git status', 'Yes')
        self.assertEqual(rule['hits'], 0)
        updated = approval_rules.record_hit(rule['id'])
        self.assertEqual(updated['hits'], 1)
        self.assertEqual(approval_rules.load_state()['rules'][0]['hits'], 1)
        self.assertIsNone(approval_rules.record_hit('missing-id'))


class HttpAndPasskeyTests(ApprovalRulesFixture):
    def test_passkey_required_for_add_and_enable_actions(self):
        calls = []

        def reject_no_passkey(handler, action):
            calls.append(action)
            raise approval.ApprovalError(403, approval.NO_PASSKEY)

        # 1. add rejected cleanly with 403 and no-passkey; nothing persisted
        h_add = make_handler('POST', body={
            'action': 'add',
            'project': 'tether',
            'tool': 'Bash',
            'pattern': 'git status',
            'choice': 'Yes',
        })
        approval_rules.post(h_add, require_passkey=reject_no_passkey)
        status, payload = self.last_response(h_add)
        self.assertEqual(status, 403)
        self.assertEqual(payload['approval'], 'no-passkey')
        self.assertEqual(calls, ['approval-rule'])
        self.assertEqual(approval_rules.load_state()['rules'], [])

        # 2. toggle_global: true rejected with 401 when passkey verifier raises 401
        def reject_401(handler, action):
            calls.append(action)
            raise approval.ApprovalError(401, 'Passkey required.')

        h_glob_on = make_handler('POST', body={'action': 'toggle_global', 'enabled': True})
        approval_rules.post(h_glob_on, require_passkey=reject_401)
        status, payload = self.last_response(h_glob_on)
        self.assertEqual(status, 401)
        self.assertEqual(payload['error'], 'Passkey required.')
        self.assertFalse(approval_rules.load_state()['enabled'])

        # 3. Real approval.py integration via passkey_checker (no passkeys enrolled -> 403 no-passkey)
        body_enable = {'action': 'toggle_global', 'enabled': True}
        h_real = make_handler('POST', body=body_enable)
        approval_rules.post(h_real, require_passkey=approval_rules.passkey_checker(body_enable))
        status, payload = self.last_response(h_real)
        self.assertEqual(status, 403)
        self.assertEqual(payload['approval'], 'no-passkey')
        self.assertEqual(payload['error'], approval.NO_PASSKEY)

        # 3b. Pre-parsed body dispatch works identically with passkey_checker
        h_parsed = make_handler('POST')
        approval_rules.post(h_parsed, require_passkey=approval_rules.passkey_checker(body_enable), body=body_enable)
        status, payload = self.last_response(h_parsed)
        self.assertEqual(status, 403)
        self.assertEqual(payload['approval'], 'no-passkey')

        # 4. require_passkey returning False or raising PermissionError -> 403
        h_false = make_handler('POST', body={'action': 'toggle_global', 'enabled': True})
        approval_rules.post(h_false, require_passkey=lambda h, a: False)
        status, payload = self.last_response(h_false)
        self.assertEqual(status, 403)
        self.assertEqual(payload['approval'], 'required')

        h_perm = make_handler('POST', body={'action': 'toggle_global', 'enabled': True})
        approval_rules.post(h_perm, require_passkey=Mock(side_effect=PermissionError('Denied')))
        status, payload = self.last_response(h_perm)
        self.assertEqual(status, 403)
        self.assertEqual(payload['error'], 'Denied')

    def test_passkey_succeeds_and_disabling_delete_preview_skip_passkey(self):
        passkey_calls = []

        def allow_passkey(handler, action):
            passkey_calls.append(action)

        # Add rule with passkey
        h_add = make_handler('POST', body={
            'action': 'add',
            'project': 'tether',
            'tool': 'Bash',
            'pattern': 'pytest *',
            'choice': 'Allow once',
        })
        approval_rules.post(h_add, require_passkey=allow_passkey)
        status, payload = self.last_response(h_add)
        self.assertEqual(status, 200)
        rule_id = payload['rule']['id']
        self.assertEqual(passkey_calls, ['approval-rule'])

        # Enable globally with passkey
        h_on = make_handler('POST', body={'action': 'toggle_global', 'enabled': True})
        approval_rules.post(h_on, require_passkey=allow_passkey)
        status, payload = self.last_response(h_on)
        self.assertEqual(status, 200)
        self.assertTrue(payload['enabled'])
        self.assertEqual(len(passkey_calls), 2)

        # Preview does NOT call passkey
        forbid_passkey = Mock(side_effect=AssertionError('Passkey must not be required'))
        h_prev = make_handler('POST', body={
            'action': 'preview',
            'project': 'tether',
            'tool': 'Bash',
            'command_text': 'pytest -q',
        })
        approval_rules.post(h_prev, require_passkey=forbid_passkey)
        status, payload = self.last_response(h_prev)
        self.assertEqual(status, 200)
        self.assertTrue(payload['matched'])
        self.assertEqual(payload['rule']['id'], rule_id)
        forbid_passkey.assert_not_called()

        # Disabling a rule (toggle: false) does NOT call passkey
        h_rule_off = make_handler('POST', body={'action': 'toggle', 'id': rule_id, 'enabled': False})
        approval_rules.post(h_rule_off, require_passkey=forbid_passkey)
        status, payload = self.last_response(h_rule_off)
        self.assertEqual(status, 200)
        self.assertFalse(payload['rule']['enabled'])
        forbid_passkey.assert_not_called()

        # Re-enabling a rule (toggle: true or flip False -> True) DOES call passkey
        h_rule_on_denied = make_handler('POST', body={'action': 'toggle', 'id': rule_id})
        approval_rules.post(h_rule_on_denied, require_passkey=lambda h, a: False)
        status, _ = self.last_response(h_rule_on_denied)
        self.assertEqual(status, 403)
        self.assertFalse(approval_rules.load_state()['rules'][0]['enabled'])

        h_rule_on = make_handler('POST', body={'action': 'toggle', 'id': rule_id, 'enabled': True})
        approval_rules.post(h_rule_on, require_passkey=allow_passkey)
        status, payload = self.last_response(h_rule_on)
        self.assertEqual(status, 200)
        self.assertTrue(payload['rule']['enabled'])
        self.assertEqual(len(passkey_calls), 3)

        # Disabling globally (toggle_global: false) does NOT call passkey
        h_off = make_handler('POST', body={'action': 'toggle_global', 'enabled': False})
        approval_rules.post(h_off, require_passkey=forbid_passkey)
        status, payload = self.last_response(h_off)
        self.assertEqual(status, 200)
        self.assertFalse(payload['enabled'])
        forbid_passkey.assert_not_called()

        # Deleting a rule does NOT call passkey
        h_del = make_handler('POST', body={'action': 'delete', 'id': rule_id})
        approval_rules.post(h_del, require_passkey=forbid_passkey)
        status, payload = self.last_response(h_del)
        self.assertEqual(status, 200)
        self.assertEqual(payload['deleted'], rule_id)
        self.assertEqual(payload['rules'], [])
        forbid_passkey.assert_not_called()

    def test_validation_fails_before_passkey_check_and_handles_http_errors(self):
        forbid_passkey = Mock(side_effect=AssertionError('Validation should fail before passkey'))

        # Reserved action rejected with 400 before passkey
        h_res = make_handler('POST', body={
            'action': 'add',
            'project': 'tether',
            'tool': 'Bash',
            'pattern': 'rm -rf /tmp/*',
            'choice': 'Yes',
        })
        approval_rules.post(h_res, require_passkey=forbid_passkey)
        status, _ = self.last_response(h_res)
        self.assertEqual(status, 400)
        forbid_passkey.assert_not_called()

        # Bare wildcard rejected with 400 before passkey
        h_wild = make_handler('POST', body={
            'action': 'add',
            'project': 'tether',
            'tool': 'Bash',
            'pattern': '*',
            'choice': 'Yes',
        })
        approval_rules.post(h_wild, require_passkey=forbid_passkey)
        status, _ = self.last_response(h_wild)
        self.assertEqual(status, 400)
        forbid_passkey.assert_not_called()

        # Unknown rule ID on toggle/delete returns 404 before passkey
        h_missing = make_handler('POST', body={'action': 'toggle', 'id': 'missing-id', 'enabled': True})
        approval_rules.post(h_missing, require_passkey=forbid_passkey)
        self.assertEqual(self.last_response(h_missing)[0], 404)
        forbid_passkey.assert_not_called()

        h_del_missing = make_handler('POST', body={'action': 'delete', 'id': 'missing-id'})
        approval_rules.post(h_del_missing, require_passkey=lambda _h, _a: True)
        self.assertEqual(self.last_response(h_del_missing)[0], 404)

        # Oversized body -> 413, bad JSON -> 400, unknown action -> 400
        h_big = make_handler('POST', body=b'{}', headers={'Content-Length': str(approval_rules.MAX_BYTES + 1)})
        approval_rules.post(h_big, require_passkey=lambda _h, _a: True)
        self.assertEqual(self.last_response(h_big)[0], 413)

        h_bad_json = make_handler('POST', body=b'{bad')
        approval_rules.post(h_bad_json, require_passkey=lambda _h, _a: True)
        self.assertEqual(self.last_response(h_bad_json)[0], 400)

        h_unknown = make_handler('POST', body={'action': 'nope'})
        approval_rules.post(h_unknown, require_passkey=lambda _h, _a: True)
        self.assertEqual(self.last_response(h_unknown)[0], 400)

    def test_approval_rule_action_registered_and_post_defaults_fail_closed(self):
        self.assertIn(approval_rules.PASSKEY_ACTION, approval.ACTIONS)

        # Standalone post(handler) without require_passkey MUST fail closed (403)
        h_add = make_handler('POST', body={
            'action': 'add',
            'project': 'tether',
            'tool': 'Bash',
            'pattern': 'git status',
            'choice': 'Yes',
        })
        approval_rules.post(h_add)
        status, payload = self.last_response(h_add)
        self.assertEqual(status, 403)
        self.assertEqual(payload['approval'], 'no-passkey')
        self.assertEqual(approval_rules.load_state()['rules'], [])

        h_glob = make_handler('POST', body={'action': 'toggle_global', 'enabled': True})
        approval_rules.post(h_glob)
        status, payload = self.last_response(h_glob)
        self.assertEqual(status, 403)
        self.assertEqual(payload['approval'], 'no-passkey')
        self.assertFalse(approval_rules.load_state()['enabled'])

        # Enabling a disabled rule without passkey also fails closed
        rule = approval_rules.add_rule('tether', 'Bash', 'git status', 'Yes', enabled=False)
        h_toggle = make_handler('POST', body={'action': 'toggle', 'id': rule['id']})
        approval_rules.post(h_toggle)
        status, payload = self.last_response(h_toggle)
        self.assertEqual(status, 403)
        self.assertEqual(payload['approval'], 'no-passkey')
        self.assertFalse(approval_rules.load_state()['rules'][0]['enabled'])

        # Explicit stub bypass works when tests intentionally skip WebAuthn
        h_add_ok = make_handler('POST', body={
            'action': 'add',
            'project': 'tether',
            'tool': 'Bash',
            'pattern': 'pytest *',
            'choice': 'Yes',
        })
        approval_rules.post(h_add_ok, require_passkey=lambda _h, _a: True)
        self.assertEqual(self.last_response(h_add_ok)[0], 200)

    def test_toggle_toctou_returns_409_conflict_if_rule_flipped_before_lock(self):
        rule = approval_rules.add_rule('tether', 'Bash', 'git status', 'Yes', enabled=True)
        real_locked = approval_rules._locked
        flipped = False

        def racing_locked():
            nonlocal flipped
            if not flipped:
                flipped = True
                # Simulate another writer flipping enabled True -> False before lock acquisition.
                approval_rules.toggle_rule(rule['id'], enabled=False)
            return real_locked()

        h_toggle = make_handler('POST', body={'action': 'toggle', 'id': rule['id']})
        with patch.object(approval_rules, '_locked', side_effect=racing_locked):
            approval_rules.post(h_toggle, require_passkey=lambda _h, _a: True)
        status, payload = self.last_response(h_toggle)
        self.assertEqual(status, 409)
        self.assertIn('changed', payload['error'].lower())

    def test_emergency_disable_and_delete_succeed_with_legacy_invalid_rule_on_disk(self):
        self.command_dir.mkdir(mode=0o700, parents=True)
        legacy_disk = {
            'enabled': True,
            'rules': [
                {
                    'id': 'legacy-bad-1',
                    'project': 'tether',
                    'tool': 'Bash',
                    'pattern': 'rm -f temp.log',
                    'choice': 'Yes',
                    'enabled': True,
                    'created_at': 1700000000,
                    'hits': 0,
                },
                {
                    'id': 'valid-good-1',
                    'project': 'tether',
                    'tool': 'Bash',
                    'pattern': 'git status',
                    'choice': 'Yes',
                    'enabled': True,
                    'created_at': 1700000000,
                    'hits': 0,
                },
            ],
        }
        self.store_file.write_text(json.dumps(legacy_disk), encoding='utf-8')
        os.chmod(self.store_file, 0o600)

        # Emergency toggle_global(enabled=False) succeeds without passkey and quarantines invalid entry
        forbid_passkey = Mock(side_effect=AssertionError('Disable must not require passkey'))
        h_off = make_handler('POST', body={'action': 'toggle_global', 'enabled': False})
        approval_rules.post(h_off, require_passkey=forbid_passkey)
        status, payload = self.last_response(h_off)
        self.assertEqual(status, 200)
        self.assertFalse(payload['enabled'])
        self.assertEqual([r['id'] for r in payload['rules']], ['valid-good-1'])
        forbid_passkey.assert_not_called()
        self.assertFalse(approval_rules.load_state(strict=True)['enabled'])

        # Legacy rule can still be explicitly deleted afterwards without error
        h_del_legacy = make_handler('POST', body={'action': 'delete', 'id': 'legacy-bad-1'})
        approval_rules.post(h_del_legacy, require_passkey=forbid_passkey)
        status, payload = self.last_response(h_del_legacy)
        self.assertEqual(status, 200)
        self.assertEqual(payload['deleted'], 'legacy-bad-1')

        # Deleting the legacy rule directly before toggle_global also works
        self.store_file.write_text(json.dumps(legacy_disk), encoding='utf-8')
        h_del_direct = make_handler('POST', body={'action': 'delete', 'id': 'legacy-bad-1'})
        approval_rules.post(h_del_direct, require_passkey=forbid_passkey)
        status, payload = self.last_response(h_del_direct)
        self.assertEqual(status, 200)
        self.assertEqual(payload['deleted'], 'legacy-bad-1')
        self.assertEqual([r['id'] for r in approval_rules.load_state(strict=True)['rules']], ['valid-good-1'])


class PersistenceTests(ApprovalRulesFixture):
    def test_private_modes_file_lock_and_atomic_replace(self):
        lock_calls = []
        real_exclusive = file_lock.exclusive

        def spy_exclusive(path, *args, **kwargs):
            lock_calls.append((Path(path), kwargs))
            return real_exclusive(path, *args, **kwargs)

        with patch.object(file_lock, 'exclusive', side_effect=spy_exclusive):
            rule = approval_rules.add_rule('tether', 'Bash', 'git status', 'Yes')
            loaded = approval_rules.load_state()

        self.assertEqual(len(loaded['rules']), 1)
        self.assertEqual(loaded['rules'][0]['id'], rule['id'])
        self.assertEqual(stat.S_IMODE(self.command_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.store_file.stat().st_mode), 0o600)
        lock_file = self.command_dir / '.approval_rules.writer.lock'
        self.assertTrue(lock_file.exists())
        self.assertEqual(stat.S_IMODE(lock_file.stat().st_mode), 0o200)
        self.assertGreaterEqual(len(lock_calls), 2)
        self.assertTrue(all(isinstance(kwargs.get('dir_fd'), int) for _, kwargs in lock_calls))
        self.assertEqual(list(self.command_dir.glob('.approval_rules-*.tmp')), [])

    def test_failed_atomic_replace_preserves_previous_file_and_cleans_temp(self):
        first = approval_rules.add_rule('tether', 'Bash', 'git status', 'Yes')
        before_bytes = self.store_file.read_bytes()

        with patch.object(approval_rules.os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                approval_rules.add_rule('tether', 'Bash', 'pytest *', 'Allow once')

        self.assertEqual(self.store_file.read_bytes(), before_bytes)
        self.assertEqual(list(self.command_dir.glob('.approval_rules-*.tmp')), [])
        self.assertEqual([r['id'] for r in approval_rules.load_state()['rules']], [first['id']])

    def test_concurrent_writes_do_not_corrupt_or_lose_rules(self):
        errors = []

        def worker(index):
            try:
                approval_rules.add_rule('tether', 'Bash', f'pytest tests/test_{index}.py', 'Yes')
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        state = approval_rules.load_state(strict=True)
        self.assertEqual(len(state['rules']), 10)
        self.assertEqual(len({r['pattern'] for r in state['rules']}), 10)

    def test_symlink_store_directory_refused_on_read_and_write(self):
        outside = self.root / 'outside_dir'
        outside.mkdir(mode=0o700)
        (outside / 'approval_rules.json').write_text(
            json.dumps({'enabled': True, 'rules': []}),
            encoding='utf-8',
        )
        os.symlink(outside, self.command_dir)

        with self.assertRaises(OSError):
            approval_rules.load_state()
        with self.assertRaises(OSError):
            approval_rules.add_rule('tether', 'Bash', 'git status', 'Yes')
        with self.assertRaises(OSError):
            approval_rules.save_state({'enabled': False, 'rules': []})

        # evaluate and HTTP get/post fail closed
        res = approval_rules.evaluate('tether', 'Bash', 'git status')
        self.assertFalse(res['matched'])
        h_get = make_handler('GET')
        approval_rules.get(h_get)
        self.assertEqual(self.last_response(h_get)[0], 503)

    def test_symlink_store_file_and_lock_file_refused(self):
        self.command_dir.mkdir(mode=0o700, parents=True)
        secret = self.root / 'secret.json'
        secret.write_text(json.dumps({'enabled': True, 'rules': []}), encoding='utf-8')
        os.symlink(secret, self.store_file)

        with self.assertRaises(OSError):
            approval_rules.load_state()
        with self.assertRaises(OSError):
            approval_rules.save_state({'enabled': False, 'rules': []})
        with self.assertRaises(OSError):
            approval_rules.add_rule('tether', 'Bash', 'git status', 'Yes')
        # Target file was never overwritten
        self.assertEqual(json.loads(secret.read_text(encoding='utf-8')), {'enabled': True, 'rules': []})
        self.assertFalse(approval_rules.evaluate('tether', 'Bash', 'git status')['matched'])

        # Symlink lock file also refused
        self.store_file.unlink()
        lock_file = self.command_dir / '.approval_rules.writer.lock'
        if os.path.lexists(lock_file):
            lock_file.unlink()
        lock_target = self.root / 'lock_target'
        lock_target.write_text('', encoding='utf-8')
        os.symlink(lock_target, lock_file)
        with self.assertRaises(OSError):
            approval_rules.load_state()
        with self.assertRaises(OSError):
            approval_rules.add_rule('tether', 'Bash', 'git status', 'Yes')

    def test_fsync_before_replace_and_fchmod_failure_closes_fd(self):
        events = []
        real_fsync = os.fsync
        real_replace = os.replace

        def spy_fsync(fd):
            events.append('fsync')
            return real_fsync(fd)

        def spy_replace(src, dst):
            events.append('replace')
            return real_replace(src, dst)

        with patch.object(approval_rules.os, 'fsync', side_effect=spy_fsync), \
                patch.object(approval_rules.os, 'replace', side_effect=spy_replace):
            approval_rules.add_rule('tether', 'Bash', 'git status', 'Yes')

        self.assertIn('fsync', events)
        self.assertIn('replace', events)
        self.assertLess(events.index('fsync'), events.index('replace'))

        # Verify fd is closed and temp file unlinked if fchmod fails before fdopen
        closed_fds = []
        real_close = os.close
        real_fchmod = os.fchmod
        fail_file_chmod = {'armed': True}

        def failing_fchmod(fd, mode):
            if mode == 0o600 and fail_file_chmod['armed']:
                fail_file_chmod['armed'] = False
                raise OSError('fchmod denied')
            return real_fchmod(fd, mode)

        def spy_close(fd):
            closed_fds.append(fd)
            return real_close(fd)

        with patch.object(approval_rules.os, 'fchmod', side_effect=failing_fchmod), \
                patch.object(approval_rules.os, 'close', side_effect=spy_close):
            with self.assertRaises(OSError):
                approval_rules.add_rule('tether', 'Bash', 'pytest *', 'Yes')

        self.assertGreaterEqual(len(closed_fds), 1)
        self.assertEqual(list(self.command_dir.glob('.approval_rules-*.tmp')), [])


class ApprovalObserverTests(ApprovalRulesFixture):
    def _entry(
        self,
        *,
        pane='%7',
        thread='thr-1',
        project='tether',
        approval_id='appr-1',
        tool='Bash',
        command='pytest -q server/',
        state='Approval',
        extra_entry=None,
        extra_approval=None,
    ):
        appr = {}
        if approval_id is not None:
            appr['id'] = approval_id
        if tool is not None:
            appr['tool'] = tool
        if command is not None:
            appr['command'] = command
        if extra_approval:
            appr.update(extra_approval)
        entry = {
            'id': pane,
            'thread': thread,
            'state': state,
            'approval': appr,
        }
        if project is not None:
            entry['project'] = project
        if extra_entry:
            entry.update(extra_entry)
        return entry

    def test_off_by_default_and_no_enabled_rules_fast_path_is_noop(self):
        respond = Mock()
        audit = Mock()
        auto_log = Mock()
        entries = [self._entry()]

        # 1. Missing store file: returns [] and does not create store dir.
        self.assertEqual(
            approval_rules.observe(entries, respond_fn=respond, audit_fn=audit, auto_log_fn=auto_log, now=1700000000),
            [],
        )
        self.assertFalse(self.command_dir.exists())
        respond.assert_not_called()
        audit.assert_not_called()
        auto_log.assert_not_called()

        # 2. Rule exists, but global toggle is still False.
        rule = approval_rules.add_rule('tether', 'Bash', 'pytest *', 'Allow once')
        self.assertEqual(
            approval_rules.observe(entries, respond_fn=respond, audit_fn=audit, auto_log_fn=auto_log, now=1700000001),
            [],
        )
        respond.assert_not_called()
        auto_log.assert_not_called()

        # 3. Globally enabled, but the only rule is disabled.
        approval_rules.set_global_enabled(True)
        approval_rules.toggle_rule(rule['id'], enabled=False)
        self.assertEqual(
            approval_rules.observe(entries, respond_fn=respond, audit_fn=audit, auto_log_fn=auto_log, now=1700000002),
            [],
        )
        respond.assert_not_called()

        # 4. Globally enabled with empty rules list.
        approval_rules.delete_rule(rule['id'])
        self.assertEqual(
            approval_rules.observe(entries, respond_fn=respond, audit_fn=audit, auto_log_fn=auto_log, now=1700000003),
            [],
        )
        respond.assert_not_called()

        # 5. Corrupt store fails closed cleanly without raising.
        self.store_file.write_text('{corrupt json', encoding='utf-8')
        self.assertEqual(
            approval_rules.observe(entries, respond_fn=respond, audit_fn=audit, auto_log_fn=auto_log, now=1700000004),
            [],
        )
        respond.assert_not_called()

    def test_skips_sleeping_showwhole_missing_fields_and_reserved_actions(self):
        approval_rules.add_rule('tether', 'Bash', 'pytest *', 'Allow once')
        approval_rules.add_rule('tether', 'Bash', 'git push *', 'Yes')
        approval_rules.set_global_enabled(True)

        entries = [
            # Sleeping variants
            self._entry(pane='%1', approval_id='a-sleep-1', state='sleeping'),
            self._entry(pane='%2', approval_id='a-sleep-2', state='Asleep'),
            self._entry(pane='%3', approval_id='a-sleep-3', extra_entry={'sleeping': True}),
            self._entry(pane='%4', approval_id='a-sleep-4', state='', extra_entry={'status': {'state': 'sleeping'}}),
            # B1391 safety: showWhole Antigravity full-card prompts MUST NEVER be auto-answered
            self._entry(pane='%5', approval_id='a-whole-1', extra_approval={'showWhole': True}),
            {
                'id': '%6',
                'project': 'tether',
                'status': {'approval': {'id': 'a-whole-2', 'tool': 'Bash', 'command': 'pytest -q', 'showWhole': True}},
            },
            # Explicitly non-actionable or unverified prompts
            self._entry(pane='%7', approval_id='a-unact', extra_approval={'actionable': False}),
            self._entry(pane='%8', approval_id='a-unver', extra_approval={'screen_verified': False}),
            # Missing approval / id / tool / command_text / pane
            {'id': '%9', 'project': 'tether'},
            {'id': '%10', 'project': 'tether', 'approval': 'not-a-dict'},
            self._entry(pane='%11', approval_id=None),
            self._entry(pane='%12', approval_id='a-notool', tool=''),
            self._entry(pane='%13', approval_id='a-nocmd', command='   '),
            {'project': 'tether', 'approval': {'id': 'a-nopane', 'tool': 'Bash', 'command': 'pytest -q'}},
            # Reserved action and shell chaining must still be blocked
            self._entry(pane='%14', approval_id='a-res', command='git push --force origin main'),
            self._entry(pane='%15', approval_id='a-chain', command='pytest -q && whoami'),
            'not-a-dict-entry',
        ]

        respond = Mock()
        audit = Mock()
        auto_log = Mock()
        events = approval_rules.observe(entries, respond_fn=respond, audit_fn=audit, auto_log_fn=auto_log, now=1700000010)

        self.assertEqual(events, [])
        respond.assert_not_called()
        audit.assert_not_called()
        auto_log.assert_not_called()
        self.assertTrue(all(r['hits'] == 0 for r in approval_rules.load_state()['rules']))

    def test_logs_conflict_once_without_acting(self):
        r1 = approval_rules.add_rule('tether', 'Bash', 'git status', 'Yes')
        r2 = approval_rules.add_rule('*', 'Bash', 'git *', 'Allow once')
        approval_rules.set_global_enabled(True)

        entry = self._entry(pane='%12', thread='thr-c', approval_id='appr-conflict', command='git status -s')
        respond = Mock()
        audit = Mock()

        first = approval_rules.observe(
            [entry],
            respond_fn=respond,
            audit_fn=audit,
            auto_log_fn=command_auto.record,
            now=1700000020,
        )
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]['status'], 'conflict')
        self.assertEqual(first[0]['pane'], '%12')
        self.assertEqual(first[0]['rules'], [r1['id'], r2['id']])
        respond.assert_not_called()
        audit.assert_not_called()
        self.assertTrue(all(r['hits'] == 0 for r in approval_rules.load_state()['rules']))

        # Repeated monitor tick with the same prompt must NOT double-log or act
        second = approval_rules.observe(
            [entry],
            respond_fn=respond,
            audit_fn=audit,
            auto_log_fn=command_auto.record,
            now=1700000022,
        )
        self.assertEqual(second, [])
        respond.assert_not_called()

        log = command_auto.read_events()
        self.assertEqual(len(log['entries']), 1)
        logged = log['entries'][0]
        self.assertEqual(logged['task'], '%12')
        self.assertEqual(logged['summary'], 'Skipped conflicting rules for Bash')
        self.assertEqual(logged['rule'], f"{r1['id']},{r2['id']}")
        self.assertEqual(logged['status'], 'conflict')

    def test_auto_answers_single_verified_match_once_increments_hits_and_logs_to_command_auto(self):
        rule = approval_rules.add_rule('tether', 'Bash', 'pytest *', 'Allow once')
        approval_rules.set_global_enabled(True)

        # Exercise `key`, `detail`, and `label` extraction fallbacks as well
        entry = {
            'id': '%7',
            'thread': 'thr-1',
            'label': 'tether:worker',
            'state': 'Approval',
            'approval': {
                'key': 'appr-key-1',
                'tool': 'Bash',
                'detail': 'pytest -q server/',
            },
        }
        respond = Mock()
        audit = Mock()

        first = approval_rules.observe(
            [entry],
            respond_fn=respond,
            audit_fn=audit,
            auto_log_fn=command_auto.record,
            now=1700000030,
        )
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]['status'], 'applied')
        self.assertEqual(first[0]['approval_id'], 'appr-key-1')
        self.assertEqual(first[0]['rule_id'], rule['id'])
        respond.assert_called_once_with(entry, 'Allow once', 'appr-key-1')
        audit.assert_called_once()
        self.assertEqual(audit.call_args.args[0], 'approval.approve')
        self.assertEqual(approval_rules.load_state()['rules'][0]['hits'], 1)

        log = command_auto.read_events()
        self.assertEqual(len(log['entries']), 1)
        logged = log['entries'][0]
        self.assertEqual(logged['task'], '%7')
        self.assertEqual(logged['summary'], 'Auto-answered Bash: pytest -q server/')
        self.assertEqual(logged['rule'], 'Bash:pytest *')
        self.assertEqual(logged['status'], 'applied')
        self.assertEqual(log['today_count'], 1)

        # Repeated 2-second monitor ticks MUST deduplicate (no double-answer, no extra hit, no extra log)
        for tick_now in (1700000032, 1700000034):
            self.assertEqual(
                approval_rules.observe(
                    [entry],
                    respond_fn=respond,
                    audit_fn=audit,
                    auto_log_fn=command_auto.record,
                    now=tick_now,
                ),
                [],
            )
        self.assertEqual(respond.call_count, 1)
        self.assertEqual(audit.call_count, 1)
        self.assertEqual(approval_rules.load_state()['rules'][0]['hits'], 1)
        self.assertEqual(len(command_auto.read_events()['entries']), 1)

        # A new approval_id on the same pane/thread IS answered
        entry_next = self._entry(pane='%7', thread='thr-1', approval_id='appr-key-2', command='pytest -v')
        res_next = approval_rules.observe(
            [entry_next],
            respond_fn=respond,
            audit_fn=audit,
            auto_log_fn=command_auto.record,
            now=1700000036,
        )
        self.assertEqual(len(res_next), 1)
        self.assertEqual(respond.call_count, 2)
        self.assertEqual(approval_rules.load_state()['rules'][0]['hits'], 2)

        # Same approval_id on a different thread IS also a distinct key
        entry_new_thread = self._entry(pane='%7', thread='thr-2', approval_id='appr-key-2', command='pytest -v')
        res_thread = approval_rules.observe(
            [entry_new_thread],
            respond_fn=respond,
            audit_fn=audit,
            auto_log_fn=command_auto.record,
            now=1700000038,
        )
        self.assertEqual(len(res_thread), 1)
        self.assertEqual(respond.call_count, 3)
        self.assertEqual(approval_rules.load_state()['rules'][0]['hits'], 3)

    def test_survives_respond_fn_error_logs_failed_and_continues_loop(self):
        approval_rules.add_rule('tether', 'Bash', 'pytest *', 'Yes')
        approval_rules.set_global_enabled(True)

        bad_entry = self._entry(pane='%20', approval_id='appr-fail', command='pytest tests/a.py')
        good_entry = self._entry(pane='%21', approval_id='appr-ok', command='pytest tests/b.py')
        calls = []

        def flaky_respond(entry, choice, approval_id):
            calls.append((entry['id'], choice, approval_id))
            if entry['id'] == '%20':
                raise RuntimeError('terminal busy')

        audit = Mock()
        with self.assertLogs(approval_rules.LOG, level='WARNING'):
            events = approval_rules.observe(
                [bad_entry, good_entry],
                respond_fn=flaky_respond,
                audit_fn=audit,
                auto_log_fn=command_auto.record,
                now=1700000040,
            )

        self.assertEqual([e['status'] for e in events], ['failed', 'applied'])
        self.assertEqual(calls, [('%20', 'Yes', 'appr-fail'), ('%21', 'Yes', 'appr-ok')])
        # Hit counter and audit only fire for the succeeded response
        self.assertEqual(approval_rules.load_state()['rules'][0]['hits'], 1)
        audit.assert_called_once()

        log = command_auto.read_events()
        statuses = {e['task']: e['status'] for e in log['entries']}
        self.assertEqual(statuses, {'%20': 'failed', '%21': 'applied'})
        self.assertEqual(log['today_count'], 1)

        # Next tick does not hammer the failed prompt again
        again = approval_rules.observe(
            [bad_entry],
            respond_fn=flaky_respond,
            audit_fn=audit,
            auto_log_fn=command_auto.record,
            now=1700000042,
        )
        self.assertEqual(again, [])
        self.assertEqual(len(calls), 2)

    def test_bounded_seen_set_evicts_oldest_and_reset_clears(self):
        approval_rules.add_rule('tether', 'Bash', 'pytest *', 'Deny')
        approval_rules.set_global_enabled(True)
        self.assertEqual(approval_rules.ApprovalObserver.MAX_SEEN, 500)

        observer = approval_rules.ApprovalObserver(max_seen=3)
        respond = Mock()
        audit = Mock()

        for idx in range(5):
            entry = {
                'id': '%30',
                'session_name': 'tether',
                'approval': {'id': f'a-{idx}', 'tool': 'Bash', 'prompt': f'pytest test_{idx}.py'},
            }
            events = observer.observe([entry], respond_fn=respond, audit_fn=audit, now=1700000050 + idx)
            self.assertEqual(len(events), 1)

        self.assertEqual(len(observer._seen), 3)
        self.assertNotIn(('%30', '', 'a-0'), observer._seen)
        self.assertNotIn(('%30', '', 'a-1'), observer._seen)
        self.assertIn(('%30', '', 'a-4'), observer._seen)
        # Deny choice maps to approval.deny audit kind
        self.assertEqual(audit.call_args.args[0], 'approval.deny')

        observer.reset()
        self.assertEqual(len(observer._seen), 0)
        res_after_reset = observer.observe(
            [self._entry(pane='%30', thread='', approval_id='a-4', command='pytest test_4.py')],
            respond_fn=respond,
            now=1700000060,
        )
        self.assertEqual(len(res_after_reset), 1)


if __name__ == '__main__':
    unittest.main()

"""Start tabs and manage review links from an agent's own Tether pane."""
import argparse
import http.client
import json
import os
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

import auth
from ask_bridge import install_settings

PATH = '/mobile/api/agent-tab'
FINISHED = 0
ERROR = 1
TIMEOUT = 3
GONE = 4
NEEDS_INPUT = 5
NO_TURN = 6
POLL = 2
# Allow 120 s for Git, 60 s for dependencies, 30 s for the agent to start, and 10 s for the request to finish.
WORKTREE_TIMEOUT = 220


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def arguments(argv):
    parser = Parser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    start = actions.add_parser('start')
    start.add_argument('--agent', choices=('claude', 'codex', 'antigravity'))
    start.add_argument('--channel', choices=('tui', 'acp'),
                       help='Claude or Antigravity: tui (terminal, default) or acp (direct connection, pilot)')
    start.add_argument('--signin', choices=('plan', 'foundry', 'google', 'gemini-key', 'vertex'),
                       help='the sign-in for this tab; default: the one chosen in Plan usage (Google sign-in for '
                            "Antigravity). vertex requires --test. A paid sign-in needs Mak's paid switch for the "
                            'role in Settings')
    start.add_argument('--model')
    start.add_argument('--effort')
    review = start.add_mutually_exclusive_group()
    review.add_argument('--review-it', action='store_true')
    review.add_argument('--reviews-me', action='store_true')
    start.add_argument('--tier', choices=('critical', 'normal', 'light'),
                       help='reviewer tier from Settings (only with --reviews-me)')
    start.add_argument('--test', action='store_true',
                       help="a throwaway tab to test a fix on a real agent: reuse this tab's idle test tab of the "
                            'same agent, or start one. Antigravity test tabs use Google sign-in by default; add '
                            '--signin vertex for Vertex AI')
    start.add_argument('--context', action='store_true')
    start.add_argument('--name')
    start.add_argument('--role', choices=('advisor', 'second-advisor'), help='name the tab after this tab and mark it with the role icon')
    start.add_argument('--cwd')
    start.add_argument('--worktree', metavar='BRANCH', help='create a new branch and worktree')
    start.add_argument('--owner', metavar='self|%N',
                       help='The placement owner defaults to this tab. Use self for a separate task in Unstacked. '
                            'Use %%N for a Claude, Codex or Antigravity tab in this tmux session.')
    start.add_argument('--stack', '--group', dest='group', metavar='NAME',
                       help='1 to 3 words that name the new tab. A helper opens in its owner’s stack. '
                            'Use Unstacked or Main for no stack. --group is the old name.')
    start.add_argument('task', nargs='?', default='')
    stop_text = ('End a review. Tether then closes the reviewer tab soon after it goes quiet and nobody views '
                 'it. To pause a review and keep the reviewer, use hold.')
    for action, help_text, about in (('stop', 'end a review and close the reviewer tab; to pause, use hold', stop_text),
                                     ('hold', 'pause new review requests and keep the link', None),
                                     ('resume', 'restart review requests on a held link', None)):
        command = actions.add_parser(action, help=help_text, description=about)
        command.add_argument('--worker', required=True)
        command.add_argument('--reviewer')
    escalate = actions.add_parser('escalate', help='hand a helper tab’s paused review to Mak')
    escalate.add_argument('--pane', required=True, help='pane of the helper tab with a review waiting on you')
    name = actions.add_parser('name', help='the exact tab name to write in a reply so Tether links it')
    name.add_argument('--pane', required=True)
    link = actions.add_parser('link', help='link an open worker and reviewer')
    link.add_argument('--worker', required=True)
    link.add_argument('--reviewer', required=True)
    actions.add_parser('list', help='show this tab’s links, test tabs, and the tabs it opened whose agent exited')
    send = actions.add_parser('send')
    send.add_argument('--pane', required=True)
    send.add_argument('text')
    close = actions.add_parser('close', help='close a finished, crashed, or verified first-run helper')
    which = close.add_mutually_exclusive_group(required=True)
    which.add_argument('--pane')
    which.add_argument('--self', action='store_true', help='close this tab after its reply ends; only when the user asks')
    dismiss = actions.add_parser('dismiss', help="choose Back in a helper's Codex app sign-in dialog")
    dismiss.add_argument('--pane', required=True)
    done = actions.add_parser('done')
    done.add_argument('--self', required=True, action='store_true', help='mark this tab Done when its task is finished and verified')
    wait = actions.add_parser('wait', description='Wait up to 600 seconds for a reply in JSON. Exit codes: '
                              '0 finished, 3 timeout (working), 4 gone, 5 needs_input (with prompt), '
                              '6 no_turn (60 s, delivery uncertain).')
    wait.add_argument('--pane', required=True)
    wait.add_argument('--timeout', type=int, default=600)
    args = parser.parse_args(argv)
    body = {'action': args.action}
    if args.action == 'start':
        if args.test:
            for flag, used in (('reviews-me', args.reviews_me), ('review-it', args.review_it),
                               ('role', args.role is not None), ('worktree', args.worktree is not None),
                               ('context', args.context),
                               ('owner', args.owner is not None and args.owner != os.environ.get('TMUX_PANE'))):
                if used:
                    parser.error(f'--test cannot be used with --{flag}.')
            body['test'] = True
        elif args.signin == 'vertex' and args.agent in (None, 'antigravity'):
            parser.error('Vertex AI is only for test tabs: add --test --signin vertex.')
        if args.channel == 'acp' and args.agent == 'codex':
            parser.error('--channel acp is only supported with --agent claude or antigravity.')
        if args.tier is not None and not args.reviews_me:
            parser.error('--tier requires --reviews-me.')
        message = sys.stdin.read() if args.task == '-' else args.task
        if not args.reviews_me and not message.strip():
            parser.error('a task is required unless --reviews-me is set')
        body.update(message=message, context=args.context,
                    review='new' if args.reviews_me else 'source' if args.review_it else False)
        for key in ('agent', 'channel', 'signin', 'model', 'effort', 'name', 'role', 'tier', 'cwd', 'worktree', 'owner', 'group'):
            value = getattr(args, key)
            if value is not None:
                body[key] = os.path.abspath(value) if key == 'cwd' else value
    elif args.action in ('stop', 'hold', 'resume', 'link'):
        body['worker'] = args.worker
        if args.reviewer is not None:
            body['reviewer'] = args.reviewer
    elif args.action in ('escalate', 'dismiss', 'name'):
        body['pane'] = args.pane
    elif args.action == 'send':
        message = sys.stdin.read() if args.text == '-' else args.text
        if not message.strip():
            parser.error('a message is required')
        body.update(pane=args.pane, message=message)
    elif args.action == 'close':
        body.update({'self': True} if args.self else {'pane': args.pane})
    elif args.action == 'done':
        body['self'] = True
    elif args.action == 'wait':
        if not 1 <= args.timeout <= 600:
            parser.error('timeout must be 1 to 600 seconds')
        body.update(pane=args.pane, timeout=args.timeout)
    return body


def http_error(exc):
    error = str(exc.code)
    try:
        reply = json.loads(exc.read(262144))
        if isinstance(reply, dict) and isinstance(reply.get('error'), str):
            error = reply['error']
    except (ValueError, OSError):
        pass
    return error


def connection(body, path=PATH):
    """(opener, request) for one local command from this tab to the Tether server, with the hook credential."""
    port = int(os.environ.get('MOBILE_TMUX_PORT') or install_settings()['port'])
    if not 1 <= port <= 65535:
        raise ValueError('Invalid port.')
    secret = auth.TOKEN_FILE.read_text().strip()
    if not secret:
        raise ValueError('Local hook authentication required.')
    credential = auth.session_value(secret)
    url = f'http://127.0.0.1:{port}'
    request = Request(url + path, json.dumps(body).encode(), headers={
        'Content-Type': 'application/json', 'Origin': url, 'X-Codex-Mobile': '1',
        # The activity log names the calling tab (B56); the server checks the pane format.
        'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': os.environ.get('TMUX_PANE') or '',
        'X-Tether-Hook': credential, 'Cookie': auth.COOKIE + '=' + credential})
    return build_opener(ProxyHandler({})), request


def main(argv=None):
    pane = os.environ.get('TMUX_PANE')
    if not pane:
        print('Run this inside a Tether tab.', file=sys.stderr)
        return 1
    try:
        body = arguments(argv)
    except ValueError as exc:
        print(f'Tether tab error: {exc}', file=sys.stderr)
        return 1
    body['session'] = pane
    try:
        waiting = body['action'] == 'wait'
        seconds = body.pop('timeout') if waiting else None
        opener, request = connection(body)
        if not waiting:
            timeout = (WORKTREE_TIMEOUT if 'worktree' in body
                       else 60 if body['action'] in ('send', 'start')
                       else 30)
            with opener.open(request, timeout=timeout) as response:
                result = json.loads(response.read(262144))
            if body['action'] == 'name':
                if result['name'] is None:
                    print(f"No linkable name for {body['pane']}: {result['reason']}. Describe the tab in words instead.")
                    return ERROR
                print(result['name'])
                return FINISHED
            print(json.dumps(result))
            if isinstance(result.get('launch_notice'), str) and result['launch_notice']:
                print(result['launch_notice'], file=sys.stderr)
            for dep in (result.get('worktree') or {}).get('deps', []):
                # A linked install prints only its hint; its detail holds the tool's own output lines.
                if dep['status'] != 'linked' or dep.get('hint'):
                    summary = dep.get('hint') or ' '.join(dep['detail'].splitlines()[:1])
                    directory = json.dumps(dep['dir'], ensure_ascii=False)
                    print(f'Worktree dependencies in {directory}: {dep["status"]}. {summary}', file=sys.stderr)
            return FINISHED
        deadline = time.monotonic() + seconds
        state, error = None, None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                result = {'status': 'timeout', 'pane': body['pane'], 'state': state, 'timeout': seconds}
                if error is not None:
                    result['error'] = error
                print(json.dumps(result))
                return TIMEOUT
            try:
                with opener.open(request, timeout=min(10, max(1, remaining))) as response:
                    result = json.loads(response.read(2 * 1024 * 1024))
                error = None
                state = result.get('state', state)
                if result['status'] != 'running':
                    code = {'finished': FINISHED, 'gone': GONE, 'needs_input': NEEDS_INPUT, 'no_turn': NO_TURN}.get(result['status'])
                    if code is None:
                        raise ValueError('Invalid helper status.')
                    print(json.dumps(result))
                    return code
            except HTTPError as exc:
                if exc.code != 503:
                    raise
                error = http_error(exc)
            except (OSError, URLError, http.client.HTTPException) as exc:
                error = str(exc)
            time.sleep(min(POLL, max(0, deadline - time.monotonic())))
    except HTTPError as exc:
        print(f'Tether tab error: {http_error(exc)}', file=sys.stderr)
    except (OSError, URLError, ValueError, KeyError):
        print('Tether tab error: Could not contact the local Tether server.', file=sys.stderr)
    return ERROR


if __name__ == '__main__':
    sys.exit(main())

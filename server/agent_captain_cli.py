"""Captain's commands: what the agent in a project's Captain tab can read and start (captain_tab.py)."""
import argparse
import http.client
import json
import os
import sys
from urllib.error import HTTPError, URLError

import agent_tab_cli

PATH = '/mobile/api/captain-agent'


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def arguments(argv):
    parser = Parser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('status', help='the helpers and tabs of this project, and the rows to paste')
    show = actions.add_parser('show', help='what one helper did and changed')
    start = actions.add_parser('start', help='start a helper; it opens no tab')
    start.add_argument('title')
    start.add_argument('--task', required=True, help='all that the helper must know (- = stdin)')
    start.add_argument('--workflow', choices=('fix', 'plan', 'cause', 'review'), default='fix')
    start.add_argument('--repo')
    start.add_argument('--ref', help='a ticket number')
    start.add_argument('--pull', type=int, dest='pull_request', help='the pull request that a review reads')
    tell = actions.add_parser('tell', help='give a helper new words from the person')
    ready = actions.add_parser('ready', help='put the card of a finished job back above the message box')
    for item in (show, tell, ready):
        item.add_argument('job', type=int)
    tell.add_argument('text', help='- = stdin')
    actions.add_parser('tab', help='the last reply of a tab of this project').add_argument('pane')
    body = {key: value for key, value in vars(parser.parse_args(argv)).items() if value is not None}
    for key in ('task', 'text'):
        if body.get(key) == '-':
            body[key] = sys.stdin.read()
    return body


def main(argv=None):
    pane = os.environ.get('TMUX_PANE')
    if not pane:
        print('Run this inside a Tether tab.', file=sys.stderr)
        return 1
    try:
        opener, request = agent_tab_cli.connection({**arguments(argv), 'session': pane}, PATH)
        with opener.open(request, timeout=30) as response:
            print(json.loads(response.read(2 * 1024 * 1024))['text'])
        return 0
    except HTTPError as exc:
        print(f'Tether Captain error: {agent_tab_cli.http_error(exc)}', file=sys.stderr)
    except ValueError as exc:
        print(f'Tether Captain error: {exc}', file=sys.stderr)
    except (OSError, URLError, KeyError, http.client.HTTPException):
        print('Tether Captain error: Could not contact the local Tether server.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())

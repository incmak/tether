"""Run event-only scripts that wake their owner tab when new events arrive."""
import argparse
import http.client
import json
import os
import sys
from urllib.error import HTTPError, URLError

import agent_tab_cli
import watches


def arguments(argv, *, prog=None):
    parser = argparse.ArgumentParser(
        prog=prog, description=__doc__,
        epilog='Your script prints one line per new event and omits message bodies. It must persist its source cursor in $TETHER_WATCH_STATE and must not re-print old '
               'events when restarted. Tether restarts it after a backend restart. Event line numbers are '
               'absolute across events.1.log and events.log. Use logs to see numbered lines from both files. '
               'The command needs the Tether port: in a Codex sandbox, run it with approval outside the sandbox.')
    actions = parser.add_subparsers(dest='action', required=True)
    add = actions.add_parser('add', help='start a script in this tab')
    add.add_argument('--name', required=True)
    add.add_argument('--cmd', required=True)
    add.add_argument('--cwd', help='absolute directory (default: the current directory)')
    add.add_argument('--min-gap', type=int, help='seconds between wakes (default: 60)')
    add.add_argument('--pane', choices=('self',), default='self')
    listing = actions.add_parser('list', help='list watches from this tab')
    listing.add_argument('--all', action='store_true', help='list watches from all tabs')
    for name, help_text in (('stop', 'turn off a watch'), ('start', 'turn on a watch or clear its failed state'),
                            ('remove', 'remove a watch and its logs'), ('adopt', 'move a watch to this tab'),
                            ('logs', 'show stderr and the last numbered events')):
        sub = actions.add_parser(name, help=help_text)
        sub.add_argument('id')
        if name == 'logs':
            sub.add_argument('-n', type=int, default=50)
    body = {key: value for key, value in vars(parser.parse_args(argv)).items() if value is not None}
    if body['action'] == 'add' and 'cwd' not in body:
        body['cwd'] = os.getcwd()
    body['action'] = {'start': 'on', 'stop': 'off'}.get(body['action'], body['action'])
    return body


def show(action, result):
    if action == 'add':
        print(f"{result['id']} started. Events: {result['spool']}.")
    elif action == 'logs':
        print('Stderr')
        for line in result['stderr']:
            print(watches.clean(line, tab=True))
        print('Events')
        for index, line in enumerate(result['events'], result['first_line']):
            print(f'{index}\t{line}')
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))


def main(argv=None, *, prog=None):
    try:
        body = arguments(argv, prog=prog)
    except OSError as exc:
        print(f'Tether watch error: {exc}', file=sys.stderr)
        return 2
    if not os.environ.get('TMUX_PANE'):
        print('Run this command in a Tether tab.', file=sys.stderr)
        return 2
    try:
        opener, request = agent_tab_cli.connection(body, watches.PATH)
    except (OSError, ValueError, KeyError) as exc:
        print(f'Tether watch error: {exc}', file=sys.stderr)
        return 2
    try:
        with opener.open(request, timeout=30) as response:
            show(body['action'], json.load(response))
        return 0
    except HTTPError as exc:
        print(f'Tether watch error: {agent_tab_cli.http_error(exc)}', file=sys.stderr)
        return 2
    except (OSError, URLError, ValueError, KeyError, http.client.HTTPException) as exc:
        print(f'Could not contact the local Tether server: {exc}', file=sys.stderr)
        return 3


if __name__ == '__main__':
    sys.exit(main())

"""Manage standing project and stack outcomes and their event watches."""
import argparse
import http.client
import json
import os
import sys
from urllib.error import HTTPError, URLError

import agent_tab_cli
import outcomes
import watches


def arguments(argv, *, prog=None):
    parser = argparse.ArgumentParser(
        prog=prog,
        description=__doc__,
        epilog='An outcome gives a project or stack a standing goal plus a Tether watch that wakes a tab when it breaks. '
               'Wire access first (scripts, paths, throwaway tabs), then hand over the goal.')
    actions = parser.add_subparsers(dest='action', required=True)

    listing = actions.add_parser('list', help='list standing outcomes for this project and stack')
    listing.add_argument('--all', action='store_true', help='list outcomes across all projects and stacks')
    listing.add_argument('--scope', choices=('project', 'stack'), help='filter to this project or this stack')

    show_p = actions.add_parser('show', help='show an outcome, its wired access, watch state and recent events')
    show_p.add_argument('id')
    show_p.add_argument('-n', type=int, default=20, help='recent watch event lines to include')

    add = actions.add_parser('add', help='create a standing outcome in this project or stack')
    add.add_argument('--title', required=True, help='short outcome title (1-80 chars)')
    add.add_argument('--goal', required=True, help='standing condition to keep true and what to do when it breaks')
    add.add_argument('--access', default='', help='wired access: scripts, paths, throwaway tabs, credentials')
    add.add_argument('--scope', choices=('project', 'stack'), default='project')
    add.add_argument('--watch-cmd', help='shell command for a new tether watch owned by this tab')
    add.add_argument('--watch-name', help='display name for the new watch (default: title)')
    add.add_argument('--watch', dest='watch_id', help='existing watch ID owned by this tab to link (e.g. W1)')
    add.add_argument('--cwd', help='absolute working directory for the outcome and watch')
    add.add_argument('--min-gap', type=int, help='seconds between watch wakes (default: 60)')
    add.add_argument('--agent', choices=('claude', 'codex', 'antigravity'), help='preferred agent when waking a new tab')
    add.add_argument('--no-auto-wake', dest='auto_wake', action='store_false', default=True,
                     help='do not auto-spawn a new tab if this tab closes and the outcome breaks')

    edit = actions.add_parser('edit', help='update an outcome title, goal, wired access or auto-wake')
    edit.add_argument('id')
    edit.add_argument('--title')
    edit.add_argument('--goal')
    edit.add_argument('--access')
    edit.add_argument('--cwd')
    edit.add_argument('--agent', choices=('claude', 'codex', 'antigravity'))
    wake_group = edit.add_mutually_exclusive_group()
    wake_group.add_argument('--auto-wake', dest='auto_wake', action='store_true', default=None)
    wake_group.add_argument('--no-auto-wake', dest='auto_wake', action='store_false')

    attach = actions.add_parser('attach', help='adopt the outcome watch to this tab, or wire a new watch command')
    attach.add_argument('id')
    attach.add_argument('--watch-cmd', help='shell command for a new tether watch owned by this tab')
    attach.add_argument('--watch-name', help='display name for the new watch')
    attach.add_argument('--watch', dest='watch_id', help='existing watch ID to adopt and link')
    attach.add_argument('--cwd', help='absolute working directory for the new watch')
    attach.add_argument('--min-gap', type=int, help='seconds between watch wakes')

    report = actions.add_parser('report', help='record the current outcome health after checking or restoring it')
    report.add_argument('id')
    report.add_argument('--status', required=True, choices=outcomes.STATUSES)
    report.add_argument('--summary', default='', help='short summary of what was checked or restored')

    remove = actions.add_parser('remove', help='remove a standing outcome (and its linked watch by default)')
    remove.add_argument('id')
    remove.add_argument('--keep-watch', action='store_true', help='unlink the watch instead of removing it')

    parsed = vars(parser.parse_args(argv))
    body = {key: value for key, value in parsed.items() if value is not None}
    if body['action'] in ('add', 'attach') and body.get('watch_cmd') and 'cwd' not in body:
        body['cwd'] = os.getcwd()
    return body


def show(action, result):
    if action == 'show':
        print(f"{result['id']}  {result['title']}  [{result['status']}] ({result['scope']})")
        if result.get('status_summary'):
            print(f"Summary: {result['status_summary']}")
        print('\nGoal:')
        print(result['goal'])
        if result.get('access'):
            print('\nWired access:')
            print(result['access'])
        watch = result.get('watch')
        if watch:
            tab = f"{watch['agent']} {watch['pane']}" + (' (live)' if watch.get('tab_alive') else ' (closed)')
            print(f"\nWatch: {watch['id']} ({watch['state']}) · {tab} · {watch['written']} event(s)")
            print(f"Command: {watch['cmd']}")
        else:
            print('\nWatch: none')
        logs = result.get('logs')
        if logs and logs.get('events'):
            print('\nRecent events:')
            for idx, line in enumerate(logs['events'], logs['first_line']):
                print(f"{idx}\t{watches.clean(line, tab=True)}")
        return
    if action == 'list':
        rows = result.get('outcomes', [])
        if not rows:
            print('No standing outcomes.')
            return
        for row in rows:
            watch = row.get('watch')
            wtxt = f"watch {watch['id']} ({watch['state']})" if watch else 'no watch'
            summary = f" — {row['status_summary']}" if row.get('status_summary') else ''
            print(f"{row['id']} [{row['status']}] {row['title']} ({row['scope']}, {wtxt}){summary}")
        return
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main(argv=None, *, prog=None):
    try:
        body = arguments(argv, prog=prog)
    except OSError as exc:
        print(f'Tether outcome error: {exc}', file=sys.stderr)
        return 2
    if not os.environ.get('TMUX_PANE'):
        print('Run this command in a Tether tab.', file=sys.stderr)
        return 2
    try:
        opener, request = agent_tab_cli.connection(body, outcomes.PATH)
    except (OSError, ValueError, KeyError) as exc:
        print(f'Tether outcome error: {exc}', file=sys.stderr)
        return 2
    try:
        with opener.open(request, timeout=30) as response:
            show(body['action'], json.load(response))
        return 0
    except HTTPError as exc:
        print(f'Tether outcome error: {agent_tab_cli.http_error(exc)}', file=sys.stderr)
        return 2
    except (OSError, URLError, ValueError, KeyError, http.client.HTTPException) as exc:
        print(f'Could not contact the local Tether server: {exc}', file=sys.stderr)
        return 3


if __name__ == '__main__':
    sys.exit(main())

"""Read and change the shared backlog from an agent's tab. An added item records which tab and chat added it.
It works on the file directly. The next command also asks Tether for a working tab count when needed."""
import argparse
from http.client import HTTPException
import json
import os
import re
import subprocess
import sys
from urllib.error import HTTPError

import agent_tab_cli
import backlog
import backlog_github
import paths
from projects import ProjectError

CHAT_ENV = {'claude': 'CLAUDE_CODE_SESSION_ID', 'codex': 'CODEX_THREAD_ID'}
CHAT = re.compile(backlog.CHAT_ID)
TMUX_ENV = re.compile(r'.*,[0-9]+,([0-9]+)')
TITLE = 100  # an item's line is its title: the Backlog sheet shows it in full. The why and how go in --detail lines.
WORKING_LIMIT = 5


def tmux_session(pane):
    """The session the pane is in now (a merge can move it). In a sandbox, the session the pane started in."""
    try:
        shown = subprocess.run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{session_id}'], capture_output=True, text=True, timeout=3)
        if shown.returncode == 0 and re.fullmatch(r'\$[0-9]+', shown.stdout.strip()):
            return shown.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    found = TMUX_ENV.fullmatch(os.environ.get('TMUX', ''))
    return f'${found[1]}' if found else ''


def tab_identity(agent):
    pane = os.environ.get('TMUX_PANE', '')
    chat = os.environ.get(CHAT_ENV[agent], '')
    return (pane if re.fullmatch(r'%[0-9]+', pane) else '', chat if CHAT.fullmatch(chat) else '')


def source(agent):
    """Who added the item: "codex · tmux $3 · pane %12 · chat 019a". A value that is missing or looks wrong stays out.
    The agent names itself: a Codex started from a Claude tab also has Claude's chat variable."""
    parts = [agent]
    pane, chat = tab_identity(agent)
    if pane:
        session = tmux_session(pane)
        if session:
            parts.append(f'tmux {session}')
        parts.append(f'pane {pane}')
    if chat:
        parts.append(f'chat {chat}')
    return ' · '.join(parts)


def project_name(start=None):
    return backlog.project_name(start)


def guess_agent():
    """No command needs --agent: a Codex tab has its thread variable. A Claude tab never does."""
    return 'codex' if CHAT.fullmatch(os.environ.get('CODEX_THREAD_ID', '')) else 'claude'


def _ask(body, what):
    """One read-only question to the Tether server from this tab. Returns the JSON reply."""
    pane = os.environ.get('TMUX_PANE')
    if not pane:
        raise ValueError('Run this inside a Tether tab.')
    try:
        opener, request = agent_tab_cli.connection(dict(body, session=pane))
        with opener.open(request, timeout=30) as response:
            raw = response.read(262144)
    except HTTPError as exc:
        raise ValueError(agent_tab_cli.http_error(exc)) from exc
    except KeyError as exc:
        raise ValueError('The local Tether port is not configured.') from exc
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f'Invalid {what} reply.') from exc


def _gone(lines):
    """The Doing lines whose tab Tether finds gone (B1457). If Tether cannot tell, none: a claim stays held."""
    if not lines:
        return set()
    try:
        result = _ask({'action': 'claims', 'lines': lines}, 'claim check')
        gone = result.get('gone') if isinstance(result, dict) else None
        if not isinstance(gone, list) or len(gone) != len(lines) or not all(type(flag) is bool for flag in gone):
            raise ValueError('Invalid claim check reply.')
    except (OSError, HTTPException, ValueError) as exc:
        print(f'Note: Tether could not check whether claiming tabs are gone ({exc}); their claims stay held.',
              file=sys.stderr)
        return set()
    return {line for line, flag in zip(lines, gone) if flag}


def _free(item, pane, chat):
    """The item's Doing line when another tab holds it and that tab is gone, else None (hand, release)."""
    doing = backlog.claim(item)
    if not doing or backlog._names(doing, pane, chat):
        return None
    return doing if doing in _gone([doing]) else None


def _working_tabs():
    result = _ask({'action': 'working'}, 'working tab')
    if not isinstance(result, dict) or not isinstance(result.get('session'), str) or not result['session']:
        raise ValueError('Invalid working tab reply.')
    for key in ('working', 'unknown'):
        rows = result.get(key)
        if not isinstance(rows, list) or any(
                not isinstance(row, dict) or not all(isinstance(row.get(field), str) for field in ('pane', 'name', 'agent'))
                for row in rows):
            raise ValueError('Invalid working tab reply.')
    return result['working'], result['unknown']


def _next(project):
    waiting = []
    priority, candidates = backlog.next_items(project, free=_gone(backlog.claims(project)), waiting=waiting)
    if priority:
        print(f'priority: {len(priority)} open priority item(s). Take one of these first:')
        print('\n'.join(f'- {item}' for item in priority))
        return
    if not candidates:
        if waiting:
            print(f'none: no ready item is left in {project or "this project"}. '
                  f'{len(waiting)} wait on items that are not done. Stop.')
            print('\n'.join(f'- {item}' for item in waiting))
        else:
            print(f'none: no open item is left in {project or "this project"}. Stop.')
        return
    try:
        working, unknown = _working_tabs()
    except (OSError, HTTPException, ValueError) as exc:
        print(f'hold: Tether could not count the working agent tabs ({exc}). Do not start a new backlog tab.')
        return
    busy = len(working) + len(unknown)
    count = f'{busy} other agent tabs are working in this session (limit {WORKING_LIMIT})'
    if busy >= WORKING_LIMIT:
        names = [row['name'] or row['pane'] for row in working]
        names += [f'{row["name"] or row["pane"]} (state unknown)' for row in unknown]
        print(f'hold: {count}: {", ".join(names)}. Do not start a new backlog tab.')
        return
    print(f'pick: {count}. Pick the open item you judge most valuable, not simply the oldest. '
          'Skip items that need a product, business or safety decision from the user.')
    print('\n'.join(f'- {item}' for item in candidates))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    shown = commands.add_parser('list', help="the inbox and this project's open items, one line each")
    shown.add_argument('--details', action='store_true', help='with every detail line of every item (long)')
    show = commands.add_parser('show', help='one item with all its detail lines')
    show.add_argument('item', help='the item ID, like B12, or part of the item text')
    add = commands.add_parser('add', help='add an open item to this project')
    add.add_argument('--agent', choices=sorted(CHAT_ENV), help='who adds it; found from the tab when left out')
    add.add_argument('--detail', action='append', default=[], help='a line under the item: the why, the files, the case; repeat for more')
    add.add_argument('--target', help='measurable target for this item, checked before done')
    add.add_argument('--needs', action='append', default=[], metavar='B12',
                     help='an item this one waits on; next and start skip it until that item is done. Repeat for more')
    add.add_argument('text', help=f'a short title, {TITLE} characters at most')
    reword = commands.add_parser('reword', help="change an item's title; its ID stays")
    reword.add_argument('item', help='the item ID, like B12, or part of the item text')
    reword.add_argument('text', help=f'a short title, {TITLE} characters at most')
    move = commands.add_parser('move', help='move an item and its details to another project')
    move.add_argument('item', help='the item ID, like B12, or part of the item text')
    move.add_argument('to', help='the project: its repository folder name, like tether; "" for the inbox')
    detail = commands.add_parser('detail', help='add a line or set the measurable target on an item')
    detail.add_argument('item', help='the item ID, like B12, or part of the item text')
    detail.add_argument('text', nargs='?', default=None, help='detail line to add under the item')
    detail.add_argument('--target', help='set or replace the measurable target for this item')
    needs = commands.add_parser('needs', help='set the items an open item waits on; --none clears the list')
    needs.add_argument('item', help='the item ID, like B12, or part of the item text')
    needs.add_argument('ids', nargs='*', metavar='B3', help='the items it waits on; this replaces the list')
    needs.add_argument('--none', action='store_true', help='it waits on nothing')
    priority_help = 'mark an open item as priority, or clear it with --off; run it only when the user asks'
    priority = commands.add_parser('priority', help=priority_help, description=priority_help)
    priority.add_argument('item', help='the item ID, like B12, or part of the item text')
    priority.add_argument('--off', action='store_true')
    next_item = commands.add_parser('next', help='check whether to pick an open item in this project')
    begin = commands.add_parser('start', help='mark an open item as in progress by this tab')
    begin.add_argument('item', help='the item ID, like B12, or part of the item text')
    begin.add_argument('--agent', choices=sorted(CHAT_ENV))
    hand = commands.add_parser('hand', help='reserve an open item for a new tab you start; refuses an item another tab holds')
    hand.add_argument('--note', metavar='PATH', help='absolute path to the handoff note')
    release = commands.add_parser('release', help="drop this tab's claim on an open item")
    for command in (hand, release):
        command.add_argument('item', help='the item ID, like B12')
        command.add_argument('--agent', choices=sorted(CHAT_ENV))
    archive = commands.add_parser('archive', help='move every finished item to backlog/DONE.md now')
    archive.add_argument('--dry-run', action='store_true', help='only count what would move')
    done = commands.add_parser('done', help='tick an open item, with what was done')
    done.add_argument('item', help='the item ID, like B12, or part of the item text')
    done.add_argument('result', nargs='?', default='', help='what was done: the commit, PR, or outcome')
    done.add_argument('--agent', choices=sorted(CHAT_ENV))
    github_help = ('sync an item with a GitHub issue or pull request (B1459). Posting speaks as the gh account: '
                   'link only when the user asks')
    github = commands.add_parser('github', help=github_help, description=github_help)
    github_commands = github.add_subparsers(dest='github_command', required=True)
    github_link = github_commands.add_parser('link', help='link an item; lines already on it are not posted')
    github_link.add_argument('item', help='the item ID, like B12')
    github_link.add_argument('issue', help='owner/repo#34, or the issue or pull request URL')
    github_link.add_argument('--as', dest='account', metavar='LOGIN',
                             help='the gh account that will post; without it, only shows what linking would do')
    github_unlink = github_commands.add_parser('unlink', help='stop syncing; nothing on GitHub changes')
    github_unlink.add_argument('item', help='the item ID, like B12')
    github_sync = github_commands.add_parser('sync', help='pull new comments and state, push new detail lines and done')
    github_sync.add_argument('item', nargs='?', help='the item ID, like B12; every linked item when left out')
    github_sync.add_argument('--dry-run', action='store_true', help='read GitHub, change nothing, show what would be posted')
    for command in (shown, add, next_item):
        command.add_argument('--project', help="the project, by its repository folder name; this tab's project when left out")
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    if raw_argv[:1] == ['detail']:
        args = detail.parse_intermixed_args(raw_argv[1:])
        args.command = 'detail'
    else:
        args = parser.parse_args(raw_argv)
    project = project_name() if getattr(args, 'project', None) is None else backlog._clean(args.project)
    if args.command in ('add', 'reword') and len(' '.join(args.text.split())) > TITLE:
        print(f'Backlog error: the title is over {TITLE} characters. Write a short title; put the rest in '
              + ('--detail "..."' if args.command == 'add' else 'detail B12 "..."') + '.', file=sys.stderr)
        return 1
    linked = _linked_item(args.item, project) if args.command in ('detail', 'done') else None
    try:
        if args.command == 'list':
            print(backlog.list_open(project) if args.details else backlog.list_brief(project))
        elif args.command == 'show':
            print(backlog.show(args.item, project))
        elif args.command == 'add':
            line = backlog.add(args.text, source(args.agent or guess_agent()), project, args.detail, target=args.target,
                               needs=args.needs)
            waits = ', '.join(f'B{number}' for number in backlog._needs_numbers(args.needs))
            print(f'Added: {backlog.brief(line)}' + (f' (needs {waits})' if waits else ''))
        elif args.command == 'reword':
            print(f'Reworded: {backlog.brief(backlog.reword(args.item, args.text, project))}')
        elif args.command == 'move':
            print(f'Moved to {args.to or "the inbox"}: {backlog.brief(backlog.move(args.item, args.to, project))}')
        elif args.command == 'detail':
            backlog.add_detail(args.item, args.text, project, *tab_identity(guess_agent()), target=args.target)
            if args.text is not None and args.target is not None:
                print('Added the detail and set the target.')
            elif args.target is not None:
                print('Set the target.')
            else:
                print('Added the detail.')
        elif args.command == 'needs':
            if bool(args.ids) == args.none:
                raise backlog.invalid('Write the IDs it waits on, like needs B12 B3 B4, or needs B12 --none.')
            line, waiting = backlog.set_needs(args.item, args.ids, project, *tab_identity(guess_agent()))
            if args.none:
                print(f'Waits on nothing: {backlog.brief(line)}')
            elif waiting:
                print(f'Waits on {", ".join(waiting)}: {backlog.brief(line)}')
            else:
                print(f'Ready (every item it needs is done): {backlog.brief(line)}')
        elif args.command == 'priority':
            line = backlog.set_priority(args.item, not args.off, project)
            print(f'Priority {"off" if args.off else "on"}: {backlog.brief(line)}')
        elif args.command == 'next':
            _next(project)
        elif args.command == 'start':
            notes = []  # the tab works on this item now: its detail lines, once, so it needs no second command
            agent = args.agent or guess_agent()
            line = backlog.start(args.item, source(agent), project, notes, *tab_identity(agent))
            print(f'Started: {backlog.brief(line)}')
            if notes:
                print('\n'.join(notes))
        elif args.command in ('hand', 'release'):
            agent = args.agent or guess_agent()
            pane, chat = tab_identity(agent)
            if args.command == 'hand':
                if args.note is not None and not (os.path.isabs(args.note) and os.path.isfile(args.note)):
                    raise backlog.invalid('--note must be an absolute path to an existing regular file.')
                line = backlog.hand(args.item, source(agent), pane, chat, project, note=args.note or '',
                                    free=_free(args.item, pane, chat))
                title = backlog.brief(line)
                ref = title.split(maxsplit=1)[0]
                print(f'Handed: {title}')
                print(f'Now start the new tab. Its task must run start {ref} first; that takes the claim. '
                      f'If the start fails, keep this reservation and ask the user; run release {ref} if the handoff is dropped.')
            else:
                print(f'Released: {backlog.brief(backlog.release(args.item, pane, chat, project, free=_free(args.item, pane, chat)))}')
        elif args.command == 'github':
            if args.github_command == 'link':
                ref, issue, kind, login, done = backlog_github.link(args.item, args.issue, args.account)
                what = 'pull request' if kind == 'pr' else 'issue'
                scope = (f'its new notes and its done result post to {issue} as {login}, from the CLI and from the '
                         f'browser{", and done closes the issue" if kind == "issue" else ""}; what it holds now does not')
                if done:
                    print(f'Linked {ref} to {issue} ({what}). From now on {scope}. '
                          f'Run github sync {ref} --dry-run to see what a sync would do.')
                else:
                    print(f'Not linked yet. Once {ref} is linked to {issue} ({what}), {scope}. '
                          f'To link, run: github link {ref} {issue} --as {login}')
            elif args.github_command == 'unlink':
                print(f'Unlinked from {backlog_github.unlink(args.item)}.')
            elif args.item:
                print('\n'.join(backlog_github.sync(args.item, dry_run=args.dry_run)))
            else:
                for ref, lines in backlog_github.sync_all(dry_run=args.dry_run).items():
                    print('\n'.join(f'{ref}: {line}' for line in lines))
        elif args.command == 'archive':
            count, before, after = backlog.archive_done(args.dry_run)
            verb = 'Would move' if args.dry_run else 'Moved'
            print(f'{verb} {count} finished items to DONE.md. The backlog: {before:,} -> {after:,} characters.')
        else:
            agent = args.agent or guess_agent()
            ready = []
            line = backlog.mark_done(args.item, project, args.result, source(agent), *tab_identity(agent), ready=ready)
            print(f'Done: {backlog.brief(line)}')
            if ready:
                print('Ready now, nothing else to wait on:\n' + '\n'.join(f'- {item}' for item in ready))
    except (ProjectError, OSError, backlog_github.SyncError) as exc:
        print(f'Backlog error: {exc}', file=sys.stderr)
        return 1
    if linked:
        _sync_linked(linked)
    return 0


def _linked_item(query, project):
    """The ID of the linked item a detail or done names, found before the change: done takes it off the open items
    that a title matches. None when it is not linked or matches nothing."""
    try:
        lines = backlog._lines(backlog.read()['text'])
        ident = backlog.ID.search(lines[backlog._match(lines, query, project, need_open=False)])
    except (ProjectError, OSError):
        return None  # an archived item, or no match: the server's sync still reaches a linked one
    return f'B{ident[1]}' if ident and backlog_github.linked(f'B{ident[1]}') else None


def _sync_linked(item):
    """After a change to a linked item, sync it. A failure only prints a note: the change stays, and the next sync
    (here or the server's) sends it."""
    try:
        lines = backlog_github.sync(item)
    except (ProjectError, OSError, backlog_github.SyncError) as exc:
        print(f'GitHub sync did not finish ({exc}). Run github sync {item} again.', file=sys.stderr)
        return
    print('\n'.join(f'GitHub: {line}' for line in lines))


if __name__ == '__main__':
    sys.exit(main())

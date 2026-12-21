"""Record feedback hints from an agent's own project tab."""
import argparse
import json
import os
import re
import subprocess
import sys

import lesson_candidates
import lessons
import paths


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def arguments(argv):
    parser = Parser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    add = actions.add_parser('add')
    kind = add.add_mutually_exclusive_group(required=True)
    kind.add_argument('--avoid', dest='kind', action='store_const', const='avoid')
    kind.add_argument('--keep', dest='kind', action='store_const', const='keep')
    add.add_argument('--source', choices=('user', 'reviewer'), default='user')
    add.add_argument('--new', dest='force_new', action='store_true')
    add.add_argument('--quote', default='')
    add.add_argument('text')
    propose = actions.add_parser('propose')  # a candidate for the person to decide on (lesson_candidates.py)
    kind = propose.add_mutually_exclusive_group(required=True)
    kind.add_argument('--avoid', dest='kind', action='store_const', const='avoid')
    kind.add_argument('--keep', dest='kind', action='store_const', const='keep')
    propose.add_argument('--quote', default='')
    propose.add_argument('text')
    for action in ('reinforce', 'propose-global'):
        actions.add_parser(action).add_argument('id')
    dispute = actions.add_parser('dispute')
    dispute.add_argument('id')
    dispute.add_argument('reason')
    win = actions.add_parser('win')
    win.add_argument('--proof', '--verified', dest='proof', required=True)
    win.add_argument('--new', dest='force_new', action='store_true')
    win.add_argument('text')
    actions.add_parser('list')
    actions.add_parser('shared')
    stats = actions.add_parser('stats')
    stats.add_argument('--days', type=int, default=14)
    return parser.parse_args(argv)


def context():
    pane = os.environ.get('TMUX_PANE', '')
    if not re.fullmatch(r'%[0-9]+', pane):
        raise ValueError('Run this inside a Tether project tab.')
    def shown(format):
        done = subprocess.run([paths.TMUX, 'display-message', '-p', '-t', pane, format],
                              capture_output=True, text=True, timeout=5)
        if done.returncode:
            raise ValueError('Could not read this tab.')
        return done.stdout.strip()
    if shown('#{@tether_helper}'):
        raise ValueError('Helper tabs cannot record lessons.')
    pid = shown('#{@project}')
    lessons.path(pid)
    command = shown('#{pane_current_command}').lower()
    agent = command if command in ('claude', 'codex') else ''
    try:
        tab = shown('#{@chat_name}')
    except (ValueError, OSError, subprocess.SubprocessError):
        tab = ''
    return pid, agent, pane, tab


SESSION = re.compile(r'[A-Za-z0-9_-]{1,80}')


def session_id(pane):
    """The conversation this tab runs now, so feedback credits the conversation that saw a shared item (B1475).
    Claude and Codex pass it to tool processes; Antigravity's is in the pane's launch record. '' when unknown."""
    for name in ('CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID'):
        value = os.environ.get(name, '')
        if SESSION.fullmatch(value):
            return value
    try:
        import agy_hooks
        done = subprocess.run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{' + agy_hooks.OPTION + '}'],
                              capture_output=True, text=True, timeout=5)
        record = agy_hooks._parse_record(done.stdout.strip()) if not done.returncode else None
    except (OSError, subprocess.SubprocessError):
        record = None
    value = (record or {}).get('conversation_id') or ''
    return value if SESSION.fullmatch(value) else ''


def main(argv=None):
    try:
        args = arguments(argv)
        pid, agent, pane, tab = context()
        if not lessons.enabled():
            print(json.dumps({'status': 'off'}))
            return 8
        if args.action == 'list':
            result = {'lessons': lessons.entries(pid), 'wins': lessons.wins(pid)}
        elif args.action == 'shared':
            result = {'items': lessons.shared_for_project(pid)}
        elif args.action == 'stats':
            result = lessons.measure(days=args.days)
        elif args.action == 'win':
            text = sys.stdin.read() if args.text == '-' else args.text
            result = lessons.add_win(pid, text, args.proof, agent, args.force_new, tab=tab, pane=pane)
        elif args.action == 'propose':
            text = sys.stdin.read() if args.text == '-' else args.text
            result = lesson_candidates.propose(pid, text, args.kind, agent, quote=args.quote, tab=tab, pane=pane)
        elif args.action == 'add':
            text = sys.stdin.read() if args.text == '-' else args.text
            result = lessons.add(pid, text, args.kind, args.source, agent, args.force_new,
                                 quote=args.quote, tab=tab, pane=pane)
        else:
            if not re.fullmatch(r'[0-9a-f]{8}', args.id):
                raise ValueError('Choose a lesson ID.')
            if args.action == 'reinforce':
                row = lessons.reinforce(pid, args.id, pane=pane, session=session_id(pane))
            elif args.action == 'dispute':
                row = lessons.dispute(pid, args.id, pane, args.reason, session=session_id(pane))
            else:
                row = lessons.propose_global(pid, args.id)
            if row is None:
                raise ValueError('That lesson is gone.')
            status = {'reinforce': 'reinforced', 'dispute': 'disputed', 'propose-global': 'proposed'}[args.action]
            result = {'status': status, 'lesson': row}
        print(json.dumps(result))
        return 9 if result.get('status') == 'similar' else 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({'error': str(exc)}))
        return 2


if __name__ == '__main__':
    sys.exit(main())

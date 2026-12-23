"""Show why messages, watch alerts and review requests did not reach a tab, from Tether's journal."""
import argparse
import re
import subprocess
import sys

UNIT = 'tether.service'
# server._log_failed_send, watches.Runner._wake, and refusals before the terminal: chat messages, agent sends.
FAILED = re.compile(r'Send to %\d+ .* failed after |Watch W\d+ alert not sent to %\d+ |/mobile/api/(?:message|agent-tab) refused: ')


def failures(lines, pane=None):
    """The failed-send lines, for one pane when given. A request refusal line names no pane, so --pane leaves it out."""
    return [line for line in lines if FAILED.search(line)
            and (pane is None or re.search(rf' to {re.escape(pane)}(?!\d)', line))]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog='A "/mobile/api/... refused" line names no tab, so --pane leaves it '
                                     'out; run without --pane to see those. Lines give the message length, not its text.')
    parser.add_argument('--pane', help='one tab, for example %%12')
    parser.add_argument('--since', default='today', help='a journalctl time, such as "2 hours ago" (default: today)')
    parser.add_argument('--limit', type=int, default=30)
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error('Use a limit of 1 or more.')
    try:
        shown = subprocess.run(['journalctl', '--user', '-u', UNIT, f'--since={args.since}', '--no-pager', '-o', 'short-iso'],
                               capture_output=True, text=True, errors='replace', timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f'Tether could not read the systemd journal ({type(exc).__name__}).', file=sys.stderr)
        return 1
    if shown.returncode:
        print(shown.stderr.strip() or 'journalctl failed.', file=sys.stderr)
        return 1
    found = failures(shown.stdout.splitlines(), args.pane)
    print('\n'.join(found[-args.limit:]) if found else 'No failed sends in the journal for that time.')
    return 0


if __name__ == '__main__':
    sys.exit(main())

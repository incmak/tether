"""Report which linked worktrees could be released and why the others are held."""
import argparse
import json
from pathlib import Path
import sys
import time

if __name__ == '__main__':
    sys.dont_write_bytecode = True

import worktree_release


def _progress(path, count):
    unit = 'worktree' if count == 1 else 'worktrees'
    print(f'Scanning {path} ({count} linked {unit})', file=sys.stderr, flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    report = commands.add_parser('report', help='Scan now and save the report.')
    report.add_argument('--json', action='store_true', help='Print the full report as JSON.')
    report.add_argument('--out', type=Path, help='Save the reports in this folder.')
    show = commands.add_parser('show', help='Read the last saved report.')
    show.add_argument('--json', action='store_true', help='Print the full report as JSON.')
    args = parser.parse_args(argv)
    if args.command == 'show':
        saved = worktree_release._load(worktree_release.report_dir())
        if not saved:
            print('No saved worktree release report.', file=sys.stderr)
            return 1
        print(json.dumps(saved, indent=2) if args.json else worktree_release.render(saved).rstrip())
        return 0
    out = args.out if args.out is not None else worktree_release.report_dir()
    start = time.monotonic()
    try:
        result = worktree_release.write_report(args.out, progress=_progress)
    except (OSError, ValueError, RuntimeError, worktree_release.ReadError) as exc:
        print(f'Worktree release report failed: {exc}', file=sys.stderr)
        return 1
    else:
        stream = sys.stderr if args.json else sys.stdout
        print(*worktree_release.summary(result), f'Report: {out.expanduser().resolve() / "report.md"}',
              sep='\n', file=stream)
        if args.json:
            print(json.dumps(result, indent=2))
        return 0
    finally:
        print(f'Elapsed: {time.monotonic() - start:.2f} seconds', file=sys.stderr, flush=True)


if __name__ == '__main__':
    sys.exit(main())

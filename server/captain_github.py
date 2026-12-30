"""What Captain asks GitHub about one pull request, through the `gh` command. Only a person's tap calls merge()."""
import json
import re
import subprocess

PASSED = ('SUCCESS', 'NEUTRAL', 'SKIPPED')
METHODS = {'MERGE': '--merge', 'SQUASH': '--squash', 'REBASE': '--rebase'}


def gh(repo, *args, timeout=120):
    done = subprocess.run(['gh', *args], cwd=repo, capture_output=True, text=True, errors='replace', timeout=timeout)
    if done.returncode:
        raise RuntimeError((done.stderr or done.stdout or 'GitHub gave no answer.').strip()[:300])
    return done.stdout.strip()


def _check(row):
    """(name, 'pass', 'wait' or 'fail', address) of one check run or commit status."""
    if 'context' in row:
        state = {'SUCCESS': 'pass', 'PENDING': 'wait', 'EXPECTED': 'wait'}.get(row.get('state'), 'fail')
        return row['context'], state, row.get('targetUrl') or ''
    state = 'wait' if row.get('status') != 'COMPLETED' else 'pass' if row.get('conclusion') in PASSED else 'fail'
    return (' / '.join(filter(None, (row.get('workflowName'), row.get('name')))), state, row.get('detailsUrl') or '')


def view(repo, origin, number):
    """{'state', 'head', 'conflict', 'known', 'checks': [(name, state, address)]}.

    GitHub lists only the last attempt of a run, so each row counts: a push run and a pull request run can share a name.
    A run that still works, or that ended before its jobs, can have no row of its own, so the runs count too."""
    row = json.loads(gh(repo, 'pr', 'view', str(number), '-R', origin, '--json',
                        'state,headRefOid,mergeable,statusCheckRollup'))
    checks = [_check(item) for item in row.get('statusCheckRollup') or []]
    if row['state'] == 'OPEN':
        for run in json.loads(gh(repo, 'run', 'list', '-R', origin, '--commit', row['headRefOid'], '--limit', '100', '--json',
                                 'status,conclusion,workflowName,url')):
            state = 'wait' if run['status'] != 'completed' else '' if run['conclusion'].upper() in PASSED else 'fail'
            if state and not any(item[1] == state and item[2].startswith(run['url'] + '/') for item in checks):
                checks.append((run['workflowName'], state, run['url']))
    return {'state': row['state'], 'head': row['headRefOid'], 'conflict': row.get('mergeable') == 'CONFLICTING',
            'known': row.get('mergeable') != 'UNKNOWN', 'checks': checks}


def merge(repo, origin, number, head):
    """Merge this exact commit with the repository's own default method."""
    method = METHODS[json.loads(gh(repo, 'repo', 'view', origin, '--json', 'viewerDefaultMergeMethod'))['viewerDefaultMergeMethod']]
    gh(repo, 'pr', 'merge', str(number), '-R', origin, method, '--match-head-commit', head)


def run_again(repo, origin, checks):
    """Start the failed jobs again. A check that is not a GitHub Actions run cannot start from here."""
    runs = {found[1] for _, state, address in checks if state == 'fail' and (found := re.search(r'/actions/runs/(\d+)', address))}
    if not runs:
        raise RuntimeError('These checks do not run on GitHub Actions. Start them again on GitHub.')
    for run in sorted(runs):
        gh(repo, 'run', 'rerun', run, '--failed', '-R', origin)


def _failed_part(log):
    """The last lines before the job's error, without the job name, the step and the time in front of each line."""
    lines = [re.sub(r'^[^\t]*\t[^\t]*\t\ufeff?(\d{4}-\d\d-\d\dT[\d:.]+Z )?', '', line) for line in log.splitlines()]
    errors = [index for index, line in enumerate(lines) if line.startswith('##[error]')]
    return '\n'.join(lines[:errors[-1] + 1] if errors else lines)[-4000:]


def failures(repo, origin, checks):
    """The failed checks and the end of their logs, for the Builder."""
    parts = []
    for name, state, address in checks:
        if state != 'fail':
            continue
        found, log = re.search(r'/job/(\d+)', address), ''
        if found and len(parts) < 4:
            try:
                log = _failed_part(gh(repo, 'run', 'view', '--job', found[1], '--log-failed', '-R', origin))
            except (RuntimeError, OSError, subprocess.SubprocessError):
                log = 'Its log could not be read.'
        parts.append(f'{name}\n{log}'.strip())
    return '\n\n'.join(parts)

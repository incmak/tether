"""Turn a new canary refusal into a separate task when its project uses Full auto."""
import json
from pathlib import Path
import re
import shlex

import autonomy
import backlog
import codex_level
import delegate
from live import ANSI
import paths
from projects import ProjectError
import roles
import tether_zone
from work_fix import LAUNCH_ERRORS


def tab_name(item, agent, version):
    return f'{item} {agent} {version} fix'


def _project_id(pane, run):
    shown = run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{@project}'],
                capture_output=True, text=True, timeout=5)
    pid = shown.stdout.strip()
    return pid if not shown.returncode and codex_level.PROJECT_ID.fullmatch(pid) else None


def _anchor(entries, folder_of, project, run):
    """(project ID, anchor tab) or a skip reason. Tabs of this repository often sit in several tmux projects (test
    and triage sessions), so the project with the most live agent tabs here is the repository's project. A tie
    is no answer: the caller keeps the Inbox item."""
    tabs = {}
    for entry in entries:
        if entry.get('agent') not in ('claude', 'codex') or entry.get('canary'):
            continue
        folder = folder_of(entry)
        if folder and backlog.project_name(folder) == project and (pid := _project_id(entry['id'], run)):
            tabs.setdefault(pid, []).append(entry)
    if not tabs:
        return 'no live agent tab of this repository has a project ID'
    ranked = sorted(tabs.items(), key=lambda pair: len(pair[1]), reverse=True)
    if len(ranked) > 1 and len(ranked[0][1]) == len(ranked[1][1]):
        return f'two projects tie with {len(ranked[0][1])} tabs of this repository'
    return ranked[0][0], ranked[0][1][0]


def _item_title(item, profile_name, entries):
    """Read only. A skipped fix must leave the backlog as it found it."""
    lines = backlog.read()['text'].splitlines()
    at = backlog._by_id(lines, int(item[1:]), need_open=True)
    if backlog._last_status(lines[at + 1:backlog._item_end(lines, at)], '- Doing:'):
        raise backlog.invalid(f'{item} is already in progress')
    if any((entry.get(key) or '').startswith(f'{item} ') for entry in entries for key in ('pane_name', 'label')):
        raise backlog.invalid(f'{item} already has a live tab')
    return backlog.brief(lines[at]).removeprefix(f'{item} ').removesuffix(f' ({profile_name} canary)')


def result_path(directory):
    text = str(directory)
    return paths.HOME / text[2:] if text.startswith('~/') else Path(directory)


def refused_rows(result):
    return {case: row for group in ('asks', 'model', 'screens', 'cases') for case, row in result.get(group, {}).items()
            if row['status'] == 'refused'}


def capture_screens(directory, rows):
    """Load only the redacted screen files that the refused rows name."""
    screens = {}
    for row in rows.values():
        if name := row.get('capture'):
            if Path(name).name != name:
                raise ValueError(f'Invalid capture file name: {name}')
            screens[name] = (directory / name).read_text(encoding='utf-8')
    return screens


def fixture_folders(repo, agent):
    return [folder.relative_to(repo) for folder in (repo / 'server/fixtures').glob(f'{agent}_*_*') if folder.is_dir()]


def _older_fixtures(folders, agent, version):
    refused = tuple(map(int, version.split('.')))
    older = []
    for folder in folders:
        found = re.fullmatch(rf'{agent}_([0-9]+\.[0-9]+\.[0-9]+)_.+', Path(folder).name)
        if found and (number := tuple(map(int, found[1].split('.')))) < refused:
            older.append((number, str(folder)))
    older.sort(key=lambda pair: pair[1])
    older.sort(key=lambda pair: pair[0], reverse=True)
    return [folder for _, folder in older[:5]]


def note(profile_name, agent, version, item, title, stamp, result, rows, folders, screens):
    """Build the handoff from the result and redacted captures without any file or tab access."""
    lines = [f'# {item}: {profile_name} {version} canary refusal (auto fix tab)', '', '## Why', '', title, stamp,
             '', '## Refusal', '']
    lines.extend(f'- {case}: {row["reason"]}' for case, row in rows.items() if row['status'] == 'refused')
    lines.extend(f'- {issue}' for issue in result['issues'])
    lines += ['', '## Captures', '', f'`{result["dir"]}`']
    for name, screen in screens.items():
        plain = '\n'.join(ANSI.sub('', screen).splitlines()[:60])
        longest = max(map(len, re.findall(r'`+', plain)), default=0)
        fence = '`' * max(3, longest + 1)
        lines += ['', f'`{name}`', '', fence, plain, fence]
    lines += ['', '## Comparison', '', 'No capture of a passing version exists. Compare with these fixtures:']
    lines.extend(f'- `{folder}/`' for folder in _older_fixtures(folders, agent, version))
    flags = result.get('changelog')
    lines += ['', '## Changelog lines flagged', '']
    lines.extend(flags[:8] if isinstance(flags, list) and flags else ['not available'])
    lines += ['', '## Fix recipe', '',
              '1. Reproduce on a throwaway tab. Capture the screen at 120 columns and at the narrow widths.',
              f'   Scrub paths and store the captures under `server/fixtures/{agent}_{version}_<kind>/`.',
              '2. Fix the general rule in the parser. Keep refusing unknown lines.',
              '3. Test the parser on the fixtures, unless AGENTS.md has a test pause in force. Check live on a '
              'throwaway tab.',
              '4. Commit, review and deploy per AGENTS.md.',
              f'5. Rerun `python3 server/{agent}_canary.py run --version {version}`. Record the result.',
              '', '## Rules', '', 'Codex level and autonomy come from the hook.',
              "Do not touch other items' tabs or worktrees."]
    return '\n'.join(lines) + '\n'


def start(profile_name, agent, version, item, result_dir, rows, *, entries, folder_of, run, lock, repo, now):
    """Open one fix tab from a live project anchor, then record its pane on the backlog item."""
    project = backlog.project_name(repo)
    try:
        found = _anchor(entries, folder_of, project, run)
        if isinstance(found, str):
            return dict(state='skipped', reason=found)
        pid, anchor = found
        level = autonomy.resolve(pid)['level']
        if level != 5:
            return dict(state='skipped', reason=f'level {level}')
        try:
            title = _item_title(item, profile_name, entries)
        except (OSError, ProjectError) as exc:
            return dict(state='skipped', reason=str(exc))

        local = tether_zone.now(now)
        stamp = local.strftime(tether_zone.STAMP_FORMAT)
        path = repo / '.release-work' / local.date().isoformat() / f'{item.lower()}-canary-{agent}-{version}' / 'HANDOFF.md'
        directory = result_path(result_dir)
        result = json.loads((directory / 'result.json').read_text(encoding='utf-8'))
        # Read the rows here for deferred jobs, after the anchor, level and item checks.
        rows = refused_rows(result) if rows is None else rows
        text = note(profile_name, agent, version, item, title, stamp, result, rows,
                    fixture_folders(repo, agent), capture_screens(directory, rows))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')

        task = (f'Run /usr/bin/python3 {shlex.quote(str(repo / "server/agent_backlog_cli.py"))} start {item} first. '
                f'Then read {path} and AGENTS.md, and do the work through review and deploy. Use a worktree for code.')
        body = dict(roles.tether_tab(), message=task, name=tab_name(item, agent, version),
                    session=anchor['id'], thread=anchor.get('thread'))
        delegate.validate(body, entries)
        with lock:
            # The anchor can move while the note is written or while another send holds the lock.
            if _project_id(anchor['id'], run) != pid:
                raise RuntimeError('Anchor changed projects before launch')
            pane, name = delegate.start(anchor, body, repo, run=run, group='')
    except LAUNCH_ERRORS as exc:
        return dict(state='failed', reason=str(exc) or type(exc).__name__)

    outcome = dict(state='started', pane=pane, name=name, note=str(path))
    home_path = '~/' + str(path.relative_to(paths.HOME)) if path.is_relative_to(paths.HOME) else str(path)
    try:
        backlog.move(item, project)
        backlog.start(item, f'claude · pane {pane}')
        backlog.add_detail(item, f'Canary fix tab {name} started {stamp}; note {home_path}.')
    except (*LAUNCH_ERRORS, ProjectError) as exc:
        outcome['error'] = str(exc) or type(exc).__name__
    return outcome

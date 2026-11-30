"""Session projects: context that agents in a tmux session get when they start.

Each tmux session has the session option @project (a random id). The id names a bundle folder,
paths.TETHER/projects/<id>/:
  project.json      name, revision (+1 on each change the person makes), budget, seen, archived_from
  INSTRUCTIONS.md   what the person wrote
  files/            pinned copies; links.json holds pins that point at files that exist elsewhere
  notes/            agent notes that the person reviews; a deleted note goes to notes/.trash/
render() builds the text an agent gets at start, resume, clear and compact. Built-in guidance has its own
allowance. The project budget covers the remaining content, and the whole prompt has a hard cap.
Rename, cd, split and close do not change the id. A bundle folder exists only after the first write."""
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import files
import paths


ID = re.compile(r'[0-9a-f]{12}')
NOTE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._ -]{0,79}\.md')
BUDGET = 4000
BUDGET_MIN, BUDGET_MAX = 1000, 10000  # 10,000 is the limit of a Claude Code hook's output
INSTRUCTIONS_LIMIT = 20000
NOTE_LIMIT = 100000
COPY_LIMIT = 1024 * 1024
PINS_LIMIT = 50
NEWEST = 5
EXCERPT = 600


class ProjectError(Exception):
    def __init__(self, status, message, *, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def invalid(message):
    return ProjectError(400, message)


def root():
    return paths.TETHER / 'projects'


def bundle(pid):
    if not isinstance(pid, str) or not ID.fullmatch(pid):
        raise invalid('Choose a project.')
    return root() / pid


# ---- the session option ----

def session_project(session_id, run=subprocess.run, *, create=True):
    """The @project id of a tmux session ($N). A session without one can get a new id."""
    if not isinstance(session_id, str) or not re.fullmatch(r'\$[0-9]+', session_id):
        raise invalid('Choose a session.')
    shown = run([paths.TMUX, 'display-message', '-p', '-t', session_id + ':', '#{session_id}\t#{session_name}\t#{@project}'],
                capture_output=True, text=True, timeout=5)
    found, _, rest = shown.stdout.rstrip('\n').partition('\t')
    name, separator, pid = rest.rpartition('\t')
    if shown.returncode or not separator or found != session_id:
        raise ProjectError(404, 'That session is gone. Refresh the list and try again.')
    if not ID.fullmatch(pid):
        if not create:
            return '', name
        pid = secrets.token_hex(6)
        set_ = run([paths.TMUX, 'set-option', '-t', session_id, '@project', pid], capture_output=True, text=True, timeout=5)
        if set_.returncode:
            raise ProjectError(500, set_.stderr.strip() or 'Could not give the session a project.')
    return pid, name


# ---- files on disk ----

def _write(path, text):
    """Write a file in one step: a reader sees the old file or the new one."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name(f'.{path.name}.{secrets.token_hex(4)}.tmp')
    try:
        with open(temp, 'x', encoding='utf-8') as out:
            out.write(text)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _read(path, limit=None):
    try:
        with open(path, encoding='utf-8', errors='replace') as source:
            return source.read(limit) if limit else source.read()
    except FileNotFoundError:
        return ''


def meta(pid):
    data = {}
    try:
        data = json.loads(_read(bundle(pid) / 'project.json') or '{}')
    except ValueError:
        pass
    data = data if isinstance(data, dict) else {}
    budget = data.get('budget')
    return {'name': data.get('name') if isinstance(data.get('name'), str) else '',
            'revision': data.get('revision') if isinstance(data.get('revision'), int) else 0,
            'budget': budget if isinstance(budget, int) and BUDGET_MIN <= budget <= BUDGET_MAX else BUDGET,
            'seen': data.get('seen') if isinstance(data.get('seen'), (int, float)) else 0,
            'archived_from': data.get('archived_from') if isinstance(data.get('archived_from'), list) else []}


def audit_name(pid):
    """Use the saved project name when the audit log can read it."""
    try:
        return meta(pid)['name'] or None
    except Exception:  # Optional audit metadata must not affect the change being recorded.
        return None


def _save_meta(pid, data):
    _write(bundle(pid) / 'project.json', json.dumps(data, indent=2) + '\n')


def _changed(pid, revision=None, **fields):
    """Save fields and count one more revision. A stale revision (another tab saved first) is refused."""
    data = meta(pid)
    if revision is not None and revision != data['revision']:
        raise ProjectError(409, 'The project changed in another tab. Reload it and try again.')
    data.update(fields, revision=data['revision'] + 1)
    _save_meta(pid, data)
    return data


def set_name(pid, name):
    """Keep the name the bundle shows in an archive. Not a revision: agents do not see it."""
    if isinstance(name, str) and name and meta(pid)['name'] != name and bundle(pid).exists():
        data = meta(pid)
        data['name'] = name
        _save_meta(pid, data)


def instructions(pid):
    return _read(bundle(pid) / 'INSTRUCTIONS.md')


def set_instructions(pid, text, revision):
    if not isinstance(text, str) or len(text) > INSTRUCTIONS_LIMIT:
        raise invalid(f'Instructions can have at most {INSTRUCTIONS_LIMIT:,} characters.')
    if not isinstance(revision, int):
        raise invalid('Reload the project and try again.')
    data = _changed(pid, revision)
    _write(bundle(pid) / 'INSTRUCTIONS.md', text.strip() + '\n' if text.strip() else '')
    return data


def set_budget(pid, chars, revision):
    if not isinstance(chars, int) or not BUDGET_MIN <= chars <= BUDGET_MAX:
        raise invalid(f'Choose a size from {BUDGET_MIN:,} to {BUDGET_MAX:,} characters.')
    return _changed(pid, revision, budget=chars)


# ---- pinned files ----

def _links(pid):
    try:
        data = json.loads(_read(bundle(pid) / 'links.json') or '[]')
    except ValueError:
        return []
    return [item for item in data if isinstance(item, dict) and isinstance(item.get('name'), str) and isinstance(item.get('path'), str)] if isinstance(data, list) else []


def pins(pid, home=None):
    """Every pin: copies in files/ first, then links. A link to a file that is gone says so."""
    home = files.files_root(home)
    folder = bundle(pid) / 'files'
    found = []
    if folder.is_dir():
        for entry in sorted(folder.iterdir()):
            if entry.is_file() and not entry.is_symlink() and not entry.name.startswith('.'):
                found.append({'name': entry.name, 'kind': 'copy', 'path': str(entry), 'size': entry.stat().st_size, 'missing': False})
    for link in _links(pid):
        real = Path(link['path'])
        found.append({'name': link['name'], 'kind': 'link', 'path': files.shown(real, home) if files.inside(real, home) else str(real),
                      'size': real.stat().st_size if real.is_file() else None, 'missing': not real.is_file()})
    return found


def pin(pid, path_text, mode, revision, home=None):
    """Pin a file from the Files explorer: a link to it, or a copy (at most 1 MB). Secret files are refused."""
    if mode not in ('link', 'copy'):
        raise invalid('Choose link or copy.')
    home = files.files_root(home)
    try:
        _, real, is_dir, _ = files.locate(path_text, home)
    except files.FilesError as exc:
        raise ProjectError(exc.status, str(exc)) from exc
    if is_dir:
        raise invalid('Pin a file, not a folder.')
    current = pins(pid, home)
    if len(current) >= PINS_LIMIT:
        raise invalid(f'A project can pin at most {PINS_LIMIT} files.')
    names = {item['name'] for item in current}
    name = real.name
    stem, dot, suffix = name.partition('.')
    count = 2
    while name in names:
        name = f'{stem} {count}{dot}{suffix}'
        count += 1
    if mode == 'link':
        if any(item['kind'] == 'link' and item['path'] == files.shown(real, home) for item in current):
            raise invalid('That file is pinned already.')
        data = _changed(pid, revision)
        _write(bundle(pid) / 'links.json', json.dumps(_links(pid) + [{'name': name, 'path': str(real)}], indent=2) + '\n')
        return data
    fd = files.open_read(home, real)
    with os.fdopen(fd, 'rb') as source:
        body = source.read(COPY_LIMIT + 1)
    if len(body) > COPY_LIMIT:
        raise invalid('A copy can be at most 1 MB. Pin a link instead.')
    data = _changed(pid, revision)
    target = bundle(pid) / 'files' / name
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(target, 'xb') as out:
        out.write(body)
    return data


def unpin(pid, name, revision):
    if not isinstance(name, str) or not name or '/' in name or name.startswith('.'):
        raise invalid('Choose a pinned file.')
    links = _links(pid)
    kept = [item for item in links if item['name'] != name]
    copy = bundle(pid) / 'files' / name
    if len(kept) == len(links) and not copy.is_file():
        raise ProjectError(404, 'That pin is gone.')
    data = _changed(pid, revision)
    if len(kept) != len(links):
        _write(bundle(pid) / 'links.json', json.dumps(kept, indent=2) + '\n')
    else:
        copy.unlink()
    return data


# ---- notes ----

def _title(text, name):
    """A note's title: the frontmatter name or description, else the first heading, else the file name."""
    lines = text.splitlines()
    if lines[:1] == ['---']:
        for line in lines[1:20]:
            if line == '---':
                break
            key, _, value = line.partition(':')
            if key.strip() in ('description', 'name') and value.strip():
                return value.strip()[:120]
    for line in lines[:30]:
        if line.startswith('#'):
            return line.lstrip('#').strip()[:120] or name
    return name


def _note(pid, name):
    if not isinstance(name, str) or not NOTE.fullmatch(name):
        raise invalid('Use a note name that ends in .md, with letters, digits, space, dot, dash or underscore.')
    return bundle(pid) / 'notes' / name


def notes(pid):
    """Every note, newest first. A note is new when it changed after the person last looked."""
    folder = bundle(pid) / 'notes'
    seen = meta(pid)['seen']
    found = []
    if folder.is_dir():
        for entry in folder.iterdir():
            if NOTE.fullmatch(entry.name) and entry.is_file() and not entry.is_symlink():
                st = entry.stat()
                found.append({'name': entry.name, 'title': _title(_read(entry, 4096), entry.name), 'size': st.st_size,
                              'mtime': int(st.st_mtime * 1000), 'new': st.st_mtime > seen})
    return sorted(found, key=lambda item: -item['mtime'])


def read_note(pid, name):
    path = _note(pid, name)
    if not path.is_file() or path.is_symlink():
        raise ProjectError(404, 'That note is gone.')
    return {'name': name, 'text': _read(path, NOTE_LIMIT)}


def write_note(pid, name, text):
    if not isinstance(text, str) or len(text) > NOTE_LIMIT:
        raise invalid(f'A note can have at most {NOTE_LIMIT:,} characters.')
    path = _note(pid, name)
    if path.is_symlink():
        raise invalid('That note is a link. Tether does not change it.')
    _write(path, text)
    return {'name': name}


def trash_name(name):
    return f'{time.strftime("%Y%m%d-%H%M%S")}-{secrets.token_hex(2)}-{name}'


def delete_note(pid, name):
    """Move the note to notes/.trash/. Nothing is deleted for good."""
    path = _note(pid, name)
    if not path.is_file() or path.is_symlink():
        raise ProjectError(404, 'That note is gone.')
    trash = path.parent / '.trash'
    trash.mkdir(mode=0o700, exist_ok=True)
    kept = trash_name(name)
    os.replace(path, trash / kept)
    return {'name': name, 'trash': kept}


def mark_seen(pid):
    if bundle(pid).exists():
        data = meta(pid)
        data['seen'] = time.time()
        _save_meta(pid, data)


# ---- what an agent gets ----

def _fit(parts, budget, *, cut=None):
    """Fit (priority, text) parts by ascending priority and keep their original reading order.

    Priorities are (tier, sort key), with negative mtime as the sort key for excerpts.
    Ties fit in input order. Cut the first overflow at a line end and omit the rest.
    Returns one string per part, in the input order ('' for a part left out).
    """
    out = [''] * len(parts)
    for index in sorted(range(len(parts)), key=lambda index: parts[index][0]):
        _, part = parts[index]
        if len(part) <= budget:
            out[index] = part
            budget -= len(part)
            continue
        note = cut or '\n[Cut to fit the project size limit. The full text is in the project folder.]\n'
        room = budget - len(note)
        if room > 200:
            out[index] = part[:room].rpartition('\n')[0] + note
        elif budget >= len(note):
            # Too little room for the body. Keep the part's heading line when it fits, so the agent knows what was cut.
            end = part.find('\n', 1) + 1
            heading = part[:end] if part.startswith('\n#') and end and end + len(note) <= budget else ''
            out[index] = heading + note
        break
    return out


def _note_parts(pid, level, found=None):
    """A notes block in reading order, with its heading attached to the first part."""
    found = notes(pid) if found is None else found
    folder = bundle(pid) / 'notes'
    heading = f'\n### {level} notes\n'
    parts = []
    for item in found[:NEWEST]:
        body = _read(folder / item['name'], EXCERPT + 1).strip()
        excerpt = f'\n#### {item["name"]}\n{body[:EXCERPT]}{" …" if len(body) > EXCERPT else ""}\n'
        parts.append(((4, -item['mtime']), heading + excerpt))
        heading = ''
    if older := found[NEWEST:]:
        lines = ''.join(f'- {item["name"]}: {item["title"]}\n' for item in older)
        parts.append(((5, 0), heading + '\nOlder notes:\n' + lines))
    return parts


def _guidance(text, pinned, instructions_heading, pins_heading):
    parts = []
    if text:
        parts.append(((2, 0), f'\n{instructions_heading}\n{text}\n'))
    if pinned:
        lines = '\n'.join(f'- {item["name"]}: {item["path"]}{" (gone)" if item["missing"] else ""}' for item in pinned)
        parts.append(((2, 0), f'\n{pins_heading}\nRead a file when the task needs it.\n{lines}\n'))
    return parts


def _group_parts(group, home, *, area=False, compact=False):
    """A group or stack's identity, guidance and notes in reading order."""
    pid, name = group['pid'], group['name']
    text = instructions(pid).strip()
    pinned = pins(pid, home)
    found = notes(pid)
    if area and not (text or pinned or found):
        return '', [], []
    folder = bundle(pid)
    level = 'Group' if area else 'Stack'
    if area:
        intro = 'Every session in this group shares this context.\n'
    else:
        intro = (f'This tab is in the stack "{name}" of this tmux session. '
                 + ('The user wrote this guidance for agents in the stack. Follow it.\n' if text or pinned else '\n'))
    # Keep the notes paths short when the group and stack share a tight budget.
    if area or compact:
        rule = f'Save {level.lower()} notes in {folder}/notes/\n'
    else:
        rule = (f'Save a fact that only this stack needs as a Markdown note in {folder}/notes/ (same rules as project notes). '
                'Facts for the whole session go in the project notes folder.\n')
    identity = f'\n## {level}: {name}\n{intro}{level} folder: {folder}\n{rule}'
    guidance = _guidance(text, pinned, f'### {level} instructions', f'### {level} pinned files')
    return identity, guidance, _note_parts(pid, level, found)


def _fit_levels(levels, tail, room):
    """Share guidance room after all identities fit. Short levels give back unused room."""
    sizes = [sum(len(part) for _, part in guidance) for _, guidance, _ in levels]
    reading_order = [''] * len(levels)
    guidance_fits = True
    for left, index in enumerate(sorted(range(len(levels)), key=sizes.__getitem__)):
        identity, guidance, cut = levels[index]
        fitted = ''.join(_fit(guidance, room // (len(levels) - left), cut=cut))
        reading_order[index] = identity + fitted
        room -= len(fitted)
        guidance_fits = guidance_fits and len(fitted) == sizes[index]
    # Lower priorities fit only after user guidance fits.
    return ''.join(reading_order), _fit(tail, room) if guidance_fits else [''] * len(tail)


def render(pid, agent='claude', home=None, group=None, backlog_project=None, area=None, *, reserve=0):
    """The text an agent gets. Reading never makes the bundle folder.
    area and group are {'pid', 'name'} for a sidebar group and a stack, respectively.
    The budget goes to identity, then user instructions and pins,
    then the open backlog, then the newest excerpts across levels, then older note titles.
    reserve: characters the caller will append inside the same hard limit.
    backlog_project: the agent's repository name (backlog.project_name). With it, the open backlog items for the inbox
    and that project are listed. The project preview has no tab, so it passes none."""
    prompt, _ = _render(pid, meta(pid), home, group, backlog_project, area, reserve=reserve)
    return prompt


def _render(pid, data, home, group=None, backlog_project=None, area=None, *, reserve=0):
    """Build the prompt and count the characters that do not use the project budget."""
    text = instructions(pid).strip()
    pinned = pins(pid, home)
    folder = bundle(pid)
    heading = '# Tether project'
    intro = (('\nProject guidance from Tether. The user wrote it for every agent in this tmux session. Follow it.\n'
              if text or pinned else '\nAgents in this tmux session share this project folder.\n')
             + f'Project folder: {folder}\n'
             + f'\n## Notes\nSave a project fact that other agents in this session need as a Markdown file in {folder}/notes/ '
             '(one topic per file, a "# Title" first line). Keep your own memory as before. The user reviews notes in Tether.\n')
    title = ': ' + data['name'] if data['name'] else ''
    session_guidance = _guidance(text, pinned, '## Instructions', '## Pinned files')
    area_identity, area_guidance, area_notes = _group_parts(area, home, area=True) if area else ('', [], [])
    stack_identity, stack_guidance, stack_notes = (
        _group_parts(group, home, compact=bool(area_identity)) if group else ('', [], []))
    precedence = ('\nWhen these parts conflict, the closest one wins: stack, then session, then group.\n'
                  if area_identity or stack_identity else '')
    fixed = ['\n## Tab icon\nOnce the task is clear, run `tmux set-option -p -t "$TMUX_PANE" @chat_icon NAME`. NAME: a lucide.dev '
             f'icon name, or svg-X after you write a 24x24 stroke SVG to {paths.TETHER}/icons/X.svg. Skip it if @chat_icon_by is "user" or "tether".\n']
    fixed.append('\n## Naming tabs\nIn replies, write the visible name of a tab in backticks, like `B69 review`: Tether links it. Never write a pane id like %71 unless the user must type it.\n')
    fixed.append('\n## Claims of absence\nBefore you say that something does not exist, cannot work, or has no fix, read the primary source for the exact version in use: '
                 'source code, official docs, or the real config. A failed search on guessed names, or a page that did not load, is not evidence of absence. '
                 'If you did not read the primary source, write "not checked", name what you did not read, and keep looking when the answer can change what the user does.\n')
    fixed.append('\n## Watchers\nTo watch for events (messages, CI, logs), use Monitor: a script prints one line per new event, no message bodies. '
                 'Re-arm it when it expires. Use CronCreate only for work due at a set time, never to poll.\n')
    cli = Path(__file__).resolve().with_name('agent_tab_cli.py')
    fixed.append(f'\n## New tabs and reviewers\nUse your own subagents for searches, research and side work. '
                 'Give separate user tasks to worker tabs. Send a full spec, use `--worktree` for code, then `wait`. '
                 'Other tabs are for reviewers, advisors or work the user wants to steer.\n'
                 f'To start a new tab or session, or a reviewer, run `{sys.executable} {cli} start ...`, not raw tmux. '
                 'Options: `--review-it` (this tab reviews each turn of the new tab), `--reviews-me` (the new tab reviews this tab), '
                 '`--agent claude|codex`, `--name NAME`, `--cwd DIR`, `--worktree BRANCH` (new branch and folder), `--context`, '
                 '`--owner self|%N` (who owns the new tab: self = a separate task, not a helper; default: this tab), '
                 '`--stack GOAL` (1–3 words; names the new tab. A helper opens in its owner\'s stack; `--stack Unstacked` = none). '
                 '`stop --worker %N [--reviewer %N]` ends a review; `list` shows this tab\'s links. '
                 '`escalate --pane %N` sends a helper tab\'s paused review to Mak. '
                 '`link --worker %N --reviewer %N` makes one open tab review another. '
                 'Start your review reply with APPROVED when nothing is wrong. '
                 '`send --pane %N "text"` (`-` = stdin) steers a tab you started. '
                 '`wait --pane %N [--timeout SECONDS]` (max 600) prints its new reply as JSON. '
                 'Exit: 0 finished, 3 timeout (still working), 4 gone, 5 needs_input (with prompt), 6 no_turn (none in 60 s; message may be lost). '
                 'When a tab you started or review is done, save a note in notes/ (what it did, outcome, findings), '
                 'then run `close --pane %N`. Busy tabs stay open. '
                 'Asked to close this tab: run `close --self` (exit 0 = it closes after your reply). '
                 'To coordinate this session\'s tabs: `agent_coordinator_cli.py claim` (same folder).\n')
    backlog = f'{sys.executable} {Path(__file__).resolve().with_name("agent_backlog_cli.py")}'
    fixed.append(f'\n## Backlog\nOne backlog serves all sessions. Change it only with `{backlog}`, never edit its file. '
                 'Commands: `list`, `add "title" --detail "why"`, `detail B12 "text"`, `start B12`, `done B12 "result"`, `move B12 PROJECT`. '
                 '`--project NAME` files elsewhere. `list`: the inbox and this project\'s open items. `show B12`: its details.\n'
                 '- Add an item, without asking, for real work outside your task over about 5 minutes. No style nits or steps of your task.\n'
                 '- Work on an item when the user asks, or when your autonomy level tells you to work the backlog. '
                 'Run `start` first. When finished, run `done` with the commit, PR, or outcome.\n'
                 '- An item that is not the task this tab was started for goes to a new tab, at every autonomy level, also mid-work. '
                 'Write a handoff note in the work-notes folder (goal, state, decisions, evidence, files, open PRs and branches, what not to redo). '
                 'Run `agent_tab_cli.py start --owner self --name "B12 two to four words" --cwd ITEM_REPO "TASK"`; TASK gives the note path and says to run `start B12` first. '
                 'Then leave the item and report the new tab name. Hand off one item, then stop.\n')
    reminder = shlex.join((sys.executable, str(Path(__file__).resolve().with_name('agent_reminder_cli.py'))))
    tools = ('\n## Tether tools\n'
             'If a Tether tool can do what the user asks, use it first. Use outside apps (Outlook, Microsoft To Do, '
             'calendar events, cron, or CronCreate) only if the user names them.\n'
             f'- Reminders ("remind me", "set a reminder", "follow up on <day>"): `{reminder} add "text" --at "YYYY-MM-DD HH:MM"` (Tether time zone).\n'
             '- Times like `in 2h`, `tomorrow 10:00`, and `10:00` also work. Use `list`, `done R3`, `snooze R3 --until "in 2h"`, or `--help` for repeats.\n'
             '- `tether tools` lists every Tether agent command with its full path and purpose.\n')
    waiting = []
    if backlog_project is not None:
        import backlog as backlog_store  # backlog imports this module
        items, count = backlog_store.summary(backlog_project)
        if items:
            shown = ''.join(f'- {item[:100]}\n' for item in items)
            more = f'{count - len(items)} more: run `list`.\n' if count > len(items) else ''
            waiting.append(((3, 0), f'\n### Open backlog items ({count})\n{shown}{more}'))
    project_notes = _note_parts(pid, 'Project')
    rules = ''.join(fixed)
    fixed_chars = len(heading) + len(intro) + len(rules) + len(tools)
    identity_chars = len(title) + len(precedence) + len(area_identity) + len(stack_identity)
    hard_limit = max(0, BUDGET_MAX - reserve)
    hard_room = hard_limit - fixed_chars - identity_chars
    if hard_room < 0:
        # With very long paths, even the reserved text can overflow. Cut at a line end so paths stay intact.
        reserved = [heading + title + intro, precedence, area_identity, stack_identity, *fixed, tools]
        prompt = ''.join(_fit([((1, 0), part) for part in reserved], hard_limit,
                              cut='\n[Cut to fit the start text limit.]\n'))
        return prompt, len(prompt)

    levels = []
    if area_identity:
        # Apply the group's own cap before deciding how much session space it can use.
        group_cut = '\n[Cut to fit. Full text is in the group folder.]\n'
        parts = area_guidance + area_notes
        fitted = _fit(parts, meta(area['pid'])['budget'], cut=group_cut)
        capped = [(priority, part) for (priority, _), part in zip(parts, fitted)]
        levels.append((area_identity, capped[:len(area_guidance)], group_cut))
        area_notes = capped[len(area_guidance):]
    project_cut = '\n[Cut to fit. Full text is in the project folder.]\n' if area_identity else None
    levels.append(('', session_guidance, project_cut))
    if stack_identity:
        levels.append((stack_identity, stack_guidance, '\n[Cut to fit. Full text is in the stack folder.]\n'))
    # Identity can use more than the selected budget, but still counts toward the hard limit.
    fixed_chars += max(0, identity_chars - data['budget'])
    room = min(max(0, data['budget'] - identity_chars), hard_room)
    tail = waiting + area_notes + project_notes + stack_notes
    main, fitted_tail = _fit_levels(levels, tail, room)
    open_items = ''.join(fitted_tail[:len(waiting)])
    extra = ''.join(fitted_tail[len(waiting):])
    prompt = heading + title + intro + precedence + main + rules + open_items + tools + extra
    return prompt, fixed_chars


def state(pid, home=None, *, session_id=None, run=subprocess.run, parent=None):
    """What the Project sheet shows."""
    data = meta(pid)
    preview, fixed_chars = _render(pid, data, home)
    result = {'id': pid, 'name': data['name'], 'revision': data['revision'], 'budget': data['budget'],
            'budget_min': BUDGET_MIN, 'budget_max': BUDGET_MAX,
            'usable_budget_max': max(BUDGET_MIN, BUDGET_MAX - fixed_chars), 'instructions': instructions(pid),
            'pins': pins(pid, home), 'notes': notes(pid), 'preview': preview,
            'chars': len(preview) - fixed_chars, 'fixed_chars': fixed_chars,
            'folder': str(bundle(pid))}
    if session_id:
        import areas
        area = areas.resolve(session_id, run)
        inherits = [dict(area, kind='group')] if area else []
        if parent:
            inherits.append(parent)
        if inherits:
            result['inherits'] = inherits
    return result


def has_context(pid, home=None):
    """True when the person gave agents in the session something: instructions, a pin or a note.
    The Notes part that every project sends does not count."""
    return bundle(pid).is_dir() and bool(instructions(pid).strip() or pins(pid, home) or notes(pid))


def area_revision(area, home=None):
    """The optional area suffix of a pane's revision mark."""
    if area and has_context(area['pid'], home):
        pid = area['pid']
        return f'+a:{pid}:{meta(pid)["revision"]}'
    return ''


def started_project(started):
    """The session project id from a pane's @project_rev."""
    return started.partition('+')[0].rpartition(':')[0]


def marks(run=subprocess.run, home=None):
    """For the sidebar: each session has project, context, revision, stale and moved. Read only: a session with
    no @project yet is left out. A pane is stale when its agent started with an older revision or another project
    (@project_rev, set by project_launch.py). The moved list has only the panes that started in another project.
    A pane with no @project_rev did not start through Tether.
    A pane in a group (groups.py) started with "pid:rev+gpid:grev"; it is stale when either part changed."""
    import areas
    import groups
    import prefs_sync
    shown = run([paths.TMUX, 'list-panes', '-a', '-f', '#{==:#{@zoom_for},}', '-F',
                 '#{session_id}\t#{@project}\t#{pane_id}\t#{@project_rev}\t#{@group}\t#{@groups}\t#{@area}'],
                capture_output=True, text=True, timeout=5)
    if shown.returncode:
        return {}
    out, revisions, area_revisions = {}, {}, {}
    stored = prefs_sync.load()
    for line in shown.stdout.splitlines():
        fields = line.split('\t', 6)
        if len(fields) not in (4, 6, 7) or not ID.fullmatch(fields[1]):
            continue
        session_id, pid, pane, started = fields[:4]
        label, raw, area_id = (fields[4:] + ['', '', ''])[:3]
        if session_id not in out:
            data = meta(pid)
            out[session_id] = {'project': pid, 'revision': data['revision'], 'stale': [], 'moved': [],
                               'context': has_context(pid, home)}
        mark = out[session_id]
        expected = f'{pid}:{mark["revision"]}'
        gpid = next((g['project'] for g in groups.parse(raw) if g['id'] == label), '') if label else ''
        if gpid:
            if gpid not in revisions:
                revisions[gpid] = meta(gpid)['revision']
            expected += f'+{gpid}:{revisions[gpid]}'
        if area_id not in area_revisions:
            area_revisions[area_id] = area_revision(areas.resolve_id(area_id, stored), home)
        expected += area_revisions[area_id]
        if started and started != expected:
            mark['stale'].append(pane)
            start_pid = started_project(started)
            if ID.fullmatch(start_pid) and start_pid != pid:
                mark['moved'].append(pane)
    return out


def was_archived(pid):
    return any((root() / '.archive').glob(f'{pid}-*'))


def unarchive(pid):
    """Move the newest archived bundle of pid back (an undo of the step that archived it). False when there is none
    or a live bundle has that id."""
    folder = bundle(pid)
    if folder.exists():
        return False
    found = sorted((root() / '.archive').glob(f'{pid}-*'))
    if not found:
        return False
    shutil.move(str(found[-1]), str(folder))
    return True


def archive(pid):
    """Move a bundle to projects/.archive/ (merge keeps the other one). It can be moved back."""
    import groups
    folder = bundle(pid)
    with groups.LOCK():  # the same cross-process lock as Context writes
        if folder.exists():
            target = root() / '.archive' / f'{pid}-{time.strftime("%Y%m%d-%H%M%S")}'
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.move(str(folder), str(target))

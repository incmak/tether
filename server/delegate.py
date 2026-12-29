"""Validate and launch a task in a new window beside its source chat."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import shlex
import subprocess
import time
import unicodedata
from uuid import uuid4

import antigravity_accounts
import antigravity_models
import antigravity_provider
import antigravity_trust
import codex_models
import codex_provider
import helper_close
import helper_tabs
import injected_prompts
import model_catalog
import pane_transition
import paths
import review_links
import review_scope
import sleep_state
import terminal_input
import worktrees
from model_catalog import CLAUDE_MODELS, EFFORTS
from terminal_input import PROFILE_NAME, UUID, antigravity_command, new_window_after


# A reviewer tab with no effort of its own starts at high (Mak, 2026-12-09: high for bug fixes and all reviews).
REVIEW_EFFORT = 'high'


def task_models(home=None, codex_signin=None):
    """codex_signin: the Codex sign-in of this launch (B1203 2c); without one, the Plan-usage choice. A Foundry
    launch runs the model its profile names, so it lists no Codex model."""
    codex = []
    if (codex_signin or codex_provider.chosen()) != 'foundry':
        try:
            rows = codex_models.rows(Path(home or paths.HOME) / '.codex')
            codex = [{'id': row['slug'], 'label': row.get('display_name') or row['slug']}
                     for row in sorted((row for row in rows if row.get('visibility') == 'list'),
                                       key=lambda row: row.get('priority', 0))]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    claude = [{'id': model, 'label': label} for model, label in CLAUDE_MODELS[:4]]
    claude += [{'id': row['slug'], 'label': row['name']} for row in model_catalog.claude()['models']]
    models = {'claude': claude, 'codex': codex}
    if antigravity_provider.status()['agy_installed']:
        # One read: the list and the loading flag belong to the same sign-in.
        models['antigravity'], loading = antigravity_models.state()
        if loading:
            models['antigravity_loading'] = True
    return models


def _check_model(agent, model, models, *, credential=None, explicit_credential=False, entries=None):
    if agent == 'antigravity':
        scoped = explicit_credential or credential == antigravity_provider.VERTEX
        installed = antigravity_provider.status()['agy_installed'] if models is None or scoped else agent in models
        if not installed:
            raise ValueError('Antigravity is not installed on this server.')
        if model is None:
            return
        rows = (antigravity_models.models(credential) if scoped else
                antigravity_models.models() if models is None else models[agent])
        allowed = [row['id'] for row in rows]
        if not isinstance(model, str) or model not in allowed:
            effective = (credential if scoped else
                         antigravity_provider.GEMINI_KEY if antigravity_provider._choice()[0] == 'gemini' else None)
            raise ValueError(antigravity_accounts.model_refusal(model, rows, credential=effective, entries=entries))
        return
    if model is None:
        return
    models = task_models() if models is None else models
    allowed = [row['id'] for row in models.get(agent, [])]
    if agent == 'claude':
        allowed += [slug for slug, _ in CLAUDE_MODELS]
    if not isinstance(model, str) or model not in allowed:
        raise ValueError('Choose a model from the list.')


def _check_launch_model(agent, model, credential, *, entries=None, run=subprocess.run):
    """Check the model again against the list of the credential this launch uses: the sign-in can change after
    validate, and agy -i starts its default model without a word for a model it does not offer."""
    if agent == 'antigravity' and model is not None:
        rows = antigravity_models.models(credential)
        if model not in [row['id'] for row in rows]:
            raise ValueError(antigravity_accounts.model_refusal(model, rows, credential=credential,
                                                                entries=entries, run=run, changed=True))


def _check_effort(agent, model, effort):
    if agent == 'antigravity' and model is not None and effort is not None:
        raise ValueError('An Antigravity model sets its own effort. Send the model or the effort, not both.')
    efforts = (*EFFORTS, 'ultra') if agent == 'codex' else EFFORTS
    if effort is not None and effort not in efforts:
        raise ValueError('Choose an effort from the list.')


def _reviewer_role(request):
    import roles
    role = request.get('launch_role') if isinstance(request, dict) else None
    return role if role in roles.TIERS else 'normal'


def _launch_credential(agent, entry, request=None):
    if agent == 'antigravity':
        review = normalize_review(request.get('review', False)) if request else None
        if request and 'signin' in request:
            _check_signin(agent, request['signin'], request.get('launch_role'), review)
            signin = request['signin']
            if signin == 'google':
                return None
            if signin == antigravity_provider.VERTEX:
                if not antigravity_provider.vertex_ready():
                    raise ValueError(antigravity_provider.VERTEX_MISSING)
                import spend_guard
                try:
                    spend_guard.check(spend_guard.VERTEX)
                except spend_guard.Paused as exc:
                    raise ValueError(str(exc)) from None
                return antigravity_provider.VERTEX
            if signin == antigravity_provider.GEMINI_KEY:
                if not antigravity_provider._key_set():
                    raise ValueError(antigravity_provider.MISSING_KEY)
                import spend_guard
                try:
                    spend_guard.check(spend_guard.GEMINI_KEY)
                except spend_guard.Paused as exc:
                    raise ValueError(str(exc)) from None
                return antigravity_provider.GEMINI_KEY
        if review == 'new' and antigravity_provider._choice()[0] == 'gemini':
            import roles
            if not roles.paid_allowed(_reviewer_role(request), agent, antigravity_provider.GEMINI_KEY):
                if antigravity_provider.google_ready():
                    return None
                raise ValueError(
                    'Antigravity is set to Gemini API key in Plan usage, paid is off for reviewers, '
                    'and Google sign-in is not ready. Sign in with Google in Plan usage to run an Antigravity reviewer.')
        try:
            credential = antigravity_provider.launch(entry)
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
        if review == 'new' and credential is not None:
            import roles
            if not roles.paid_allowed(_reviewer_role(request), agent, credential):
                if antigravity_provider.google_ready():
                    return None
                raise ValueError(
                    'Antigravity resolved to a paid sign-in, paid is off for reviewers, '
                    'and Google sign-in is not ready. Sign in with Google in Plan usage to run an Antigravity reviewer.')
        return credential
    return None


def _check_signin(agent, signin, role, review):
    """A per-launch sign-in (B1203 2c). role comes from the server (agent_tabs, work_fix, canary_fix), never from a
    browser body: check_place refuses a sign-in there. A paid sign-in needs roles.paid_allowed()."""
    import roles
    if not isinstance(signin, str) or signin not in roles.SIGNINS[agent]:
        raise ValueError('That sign-in does not belong to this agent.')
    if agent == 'antigravity' and signin == antigravity_provider.VERTEX and role != 'test':
        raise ValueError(antigravity_provider.VERTEX_TEST_ONLY)
    if roles.is_paid(agent, signin):
        if review == 'new':
            raise ValueError('A reviewer tab uses a free sign-in until the next update.')
        if not roles.paid_allowed(role, agent, signin):
            if signin == antigravity_provider.VERTEX:
                raise ValueError('vertex is a paid sign-in, and paid is off for the test role. '
                                 'Mak turns it on for Antigravity on Vertex AI in Settings.')
            raise ValueError(f'{signin} is a paid sign-in, and paid is off for the {role or "new-tabs"} role. '
                             'Mak turns it on in Settings, or chooses the sign-in in Plan usage.')


def _launch_profile(agent, body):
    """The Codex profile of this launch: a per-launch sign-in, checked again under the send lock (Mak can turn paid
    off between validate and start), or else the Plan-usage choice."""
    if agent != 'codex':
        return None
    if 'signin' not in body:
        return codex_provider.launch_profile()
    _check_signin(agent, body['signin'], body.get('launch_role'), normalize_review(body.get('review', False)))
    if body['signin'] == 'plan':
        return None
    ready, hint, _ = codex_provider.readiness()
    if not ready:
        raise RuntimeError(hint)
    import spend_guard
    spend_guard.check(spend_guard.FOUNDRY)
    return codex_provider.PROFILE


def normalize_review(value):
    if value is False:
        return None
    if value is True or (isinstance(value, str) and value == 'source'):
        return 'source'
    if isinstance(value, str) and value == 'new':
        return 'new'
    raise ValueError('Context and review must be true or false.')


def validate(body, entries, models=None):
    pane = body.get('session')
    if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
        raise ValueError('Select a chat tab for the new task.')
    entry = next((item for item in entries if item['id'] == pane), None)
    if entry is None:
        raise ValueError('That session has ended. Select another tab.')
    sleep_state.check_thread(entry, body.get('thread'))
    if body.get('thread') != entry.get('thread'):
        raise ValueError('This tab changed conversations. Reload it and try again.')
    agent = body.get('agent')
    if agent not in ('claude', 'codex', 'antigravity'):
        raise ValueError('Choose Claude, Codex or Antigravity for the new task.')
    channel = body.get('channel')
    if channel is not None:
        if channel not in ('tui', 'acp'):
            raise ValueError('Choose tui or acp for channel.')
        if channel == 'acp' and agent in ('claude', 'codex'):
            import claude_acp
            import codex_acp
            if why := (claude_acp if agent == 'claude' else codex_acp).refusal():
                raise ValueError(why)
    _check_effort(agent, body.get('model'), body.get('effort'))
    review = normalize_review(body.get('review', False))
    if 'signin' in body:
        _check_signin(agent, body['signin'], body.get('launch_role'), review)
    reviewer_fallback = (agent == 'antigravity' and review == 'new' and 'signin' not in body
                         and antigravity_provider._choice()[0] == 'gemini')
    explicit_credential = agent == 'antigravity' and ('signin' in body or reviewer_fallback)
    credential = _launch_credential(agent, entry, body) if explicit_credential else None
    if models is None and agent == 'codex' and isinstance(body.get('signin'), str):
        models = task_models(codex_signin=body['signin'])
    _check_model(agent, body.get('model'), models, credential=credential, explicit_credential=explicit_credential,
                 entries=entries)
    if 'worktree' in body and review == 'new':
        raise ValueError("A reviewer tab stays in this tab's folder, so it can see the work. Turn off the new worktree or the new tab review.")
    message = body.get('message')
    if not isinstance(message, str) or not (0 if review == 'new' else 1) <= len(message.strip()) <= 20000:
        raise ValueError('Enter a task with 1 to 20000 characters.')
    if any(unicodedata.category(char) == 'Cc' and char not in '\n\t' for char in message):
        raise ValueError('The task contains terminal control characters.')
    if not isinstance(body.get('context', False), bool):
        raise ValueError('Context and review must be true or false.')
    if body.get('role') is not None and (not isinstance(body['role'], str) or body['role'] not in ROLES):
        raise ValueError('Choose a tab role from the list.')
    if body.get('role') and (review or 'name' in body):
        raise ValueError('A helper role names the tab itself. Do not add a name or a review.')
    if 'name' in body:
        name = body['name']
        if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 60
                or any(unicodedata.category(char) == 'Cc' for char in name)):
            raise ValueError('Enter a tab name with 1 to 60 characters and no control characters.')
    supported = entry.get('agent') in ('claude', 'codex', 'antigravity')
    thread = entry.get('thread')
    if review and entry.get('agent') == 'antigravity' and entry.get('agy_credential') == antigravity_provider.VERTEX:
        raise ValueError('Vertex AI test tabs cannot join review links.')
    if review == 'new' and (not supported or not entry.get('writable')
                            or not isinstance(thread, str) or not UUID.fullmatch(thread)
                            or entry.get('pending_conversation') or not entry.get('transcript')):
        raise ValueError('A reviewer tab needs a Claude, Codex or Antigravity chat with a saved conversation. Send a first message, then try again.')
    if review == 'new':
        review_links.check_cap(pane, thread)
    if body.get('context') and (not supported or not isinstance(thread, str)
                                or not UUID.fullmatch(thread) or entry.get('pending_conversation')):
        raise ValueError('Context needs a Claude, Codex or Antigravity chat with a saved conversation. Send a first message, then try again.')
    if review == 'source' and (not supported or not entry.get('writable')):
        raise ValueError('Review needs a writable Claude, Codex or Antigravity chat.')
    if not explicit_credential:
        credential = _launch_credential(agent, entry, body)
    if review and agent == 'antigravity' and credential == antigravity_provider.VERTEX:
        raise ValueError('Vertex AI test tabs cannot join review links.')
    return entry


# Helper roles (agent_advisor_cli.py): the tab is named after the tab it helps (40 characters, the pane name limit), so two advisors in one session differ,
# and wears an icon that marks the role. @chat_icon_by "tether" tells the helper to keep that icon (projects.render).
ROLES = {'advisor': ('Advisor', 'lightbulb'), 'second-advisor': ('Advisor 2', 'lightbulb')}


def task_name(message):
    name = ' '.join(message.strip().split('\n', 1)[0].split())
    if len(name) <= 32:
        return name
    prefix = name[:32]
    if name[32] != ' ' and ' ' in prefix:
        prefix = prefix.rsplit(' ', 1)[0]
    return prefix.rstrip() + '…'


BRIEF_TURNS = 6       # recent user and assistant messages in a context brief
BRIEF_EACH = 600      # characters kept from each message
BRIEF_TOTAL = 3000    # characters for the whole brief: the new chat gets a short start, not the whole chat


def brief(messages):
    """The last few user and assistant texts, each cut short, oldest first. Tool output is left out."""
    picked, total = [], 0
    for message in reversed(messages or []):
        if isinstance(message, dict) and message.get('source') in ('tether', injected_prompts.UNKNOWN_RECEIPT):
            continue
        text = message.get('text') if isinstance(message, dict) else None
        role = message.get('role') if isinstance(message, dict) else None
        if role not in ('user', 'assistant') or not isinstance(text, str) or not text.strip():
            continue
        text = ' '.join(text.split())
        if len(text) > BRIEF_EACH:
            text = text[:BRIEF_EACH].rstrip() + '…'
        line = ('User: ' if role == 'user' else 'Agent: ') + text
        if total + len(line) > BRIEF_TOTAL:
            break
        picked.append(line)
        total += len(line)
        if len(picked) >= BRIEF_TURNS:
            break
    return '\n\n'.join(reversed(picked))


def _git_marker(path):
    """A .git folder with HEAD, or a .git file that points to a folder (a linked worktree or a submodule). Git skips
    other .git entries, such as an empty folder, when it looks for the repository."""
    if os.path.isdir(path):
        return os.path.isfile(os.path.join(path, 'HEAD'))
    try:
        with open(path, encoding='utf-8') as stream:
            line = stream.readline(4096).strip()
    except (OSError, UnicodeDecodeError):
        return False
    target = line.removeprefix('gitdir:').strip() if line.startswith('gitdir:') else ''
    return bool(target) and os.path.isdir(os.path.join(os.path.dirname(path), target))


CLAUDE_MD = ('CLAUDE.md', os.path.join('.claude', 'CLAUDE.md'), 'CLAUDE.local.md')
# Claude Code reads "@path" as an import, except in code blocks and code spans.
CODE = re.compile(r'^(```|~~~).*?^\1[^\n]*$|`[^`\n]*`', re.M | re.S)
IMPORT = re.compile(r'(?:^|\s)@[~./\w-]')


def _imports(folder):
    for name in CLAUDE_MD:
        try:
            with open(os.path.join(folder, name), encoding='utf-8', errors='replace') as stream:
                text = stream.read(256 * 1024)
        except OSError:
            continue
        if IMPORT.search(CODE.sub('', text)):
            return True
    return False


def claude_start_folder(folder):
    """Return (start folder, work folder or None) for a new Claude tab (B1272).

    Claude Code loads the CLAUDE.md of each folder above its folder. When one imports a file outside the start folder
    (such as "@AGENTS.md" in a project folder above it), Claude Code asks "allow external imports" once per new
    folder, and a tab that automation starts waits on that dialog. So the tab starts at the highest folder whose
    CLAUDE.md imports, where the import is inside, and its prompt names the work folder. The search stays below the
    home folder and stops at the first git top, so a tab never leaves its own repository or worktree and keeps that
    repository's .claude settings. A repository below an importing folder still asks once (not fixed here)."""
    start = os.path.abspath(folder)
    if not os.path.isdir(start):
        return folder, None
    stops = {os.path.abspath(str(paths.HOME)), os.path.abspath(os.path.expanduser('~'))}
    found, path = None, start
    while path not in stops and os.path.dirname(path) != path:
        if _imports(path):
            found = path
        if _git_marker(os.path.join(path, '.git')):
            break
        path = os.path.dirname(path)
    if found is None or found == start:
        return folder, None
    return found, start


def work_folder_text(work):
    return (f'\n\nWork folder: {work}. This tab starts in the project folder above it, so Claude Code loads the '
            'project CLAUDE.md without an import question. Relative paths in this task start from the work folder.')


_AGENT_NAMES = {'claude': 'Claude', 'codex': 'Codex', 'antigravity': 'Antigravity'}


def prompt_text(entry, message, agent, *, context=False, review=False, recent=''):
    text = message.strip()
    if context:
        source = _AGENT_NAMES.get(entry['agent'], 'Codex')
        head = f'Context: this task comes from another {source} chat in this project.'
        if recent:
            head += f' Its recent turns, cut short:\n\n{recent}\n\n'
        else:
            head += ' '
        head += f"Its full transcript (JSONL) is at {entry['transcript']}. Read it only if the task needs more.\n\nTask:\n"
        text = head + text
    if review:
        text += '\n\nWhen you finish, stop and wait: a reviewer in another tab reads your work and may send follow-ups.'
    return text


def source_title(entry, fallback='that tab'):
    return entry.get('pane_name') or entry.get('agent_name') or entry.get('label') or fallback


def reviewer_prompt(entry, message, recent):
    agent = _AGENT_NAMES.get(entry['agent'], 'Codex')
    text = (f'You are the reviewer of the {agent} tab “{source_title(entry)}” ({entry["id"]}) in this project.'
            f'\n\nWhat to check:\n{message.strip() or "Check the work in that tab."}')
    if recent:
        text += f'\n\nIts recent turns, cut short:\n\n{recent}'
    return (text + f'\n\nIts full transcript (JSONL) is at {entry["transcript"]}. Read it when you review.'
            '\n\nDo not change its work and do not send to that tab yourself. Reply only "Ready." now and stop. '
            'Tether sends you a review request after that tab finishes a turn, and it sends your reply back to that tab.')


def write_prompt(text):
    directory = paths.CACHE / 'delegate'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    cutoff = time.time() - 7 * 24 * 60 * 60
    for old in directory.iterdir():
        try:
            if old.is_file() and old.stat().st_mtime < cutoff:
                old.unlink()
        except FileNotFoundError:  # another request may have pruned it
            pass
    path = directory / f'{uuid4().hex}.md'
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
        stream.write(text)
    return path


def _check_profile(profile):
    if profile is not None and (not isinstance(profile, str) or not PROFILE_NAME.fullmatch(profile)):
        raise ValueError('Choose a supported Codex provider.')


def agy_full_auto():
    """Settings › Agents › Antigravity full auto (synced pref agyFullAuto), fail-closed (B1404)."""
    return antigravity_provider.full_auto_enabled()


def write_pictures(agent, message):
    """The file with the uploaded pictures of a new Codex task, or None. Codex keeps a path in its first prompt as plain
    text, so --image must attach the picture (B1695). The path also stays in the text: it shows which picture is meant.
    A deleted picture stays a path, and so does one in a folder with a comma, which Codex takes as two pictures.
    message: only the task, because the turns of another chat can hold pictures too."""
    if agent != 'codex':
        return None
    found = dict.fromkeys(re.findall(rf'(?<!\S){terminal_input._uploaded_image()}(?=\s|$)', message))
    pictures = [picture for picture in found if ',' not in picture and os.path.isfile(picture)]
    return write_prompt(','.join(pictures)) if pictures else None


def launch_command(entry, agent, path, name, *, context=False, profile=None, model=None, effort=None, credential=None,
                   agent_started=False, hooks_dir=None, agy_settings=None, agy_home=None, agy_mode=None,
                   agy_binary=None, pictures=None):
    """agent_started: an agent or a review opened this tab. Codex then hides its rate-limit model nudge, which nobody
    would answer (B1214). tether-codex adds the same flag on a resume in this pane (project_launch.agent_started_tab).
    pictures: the file from write_pictures."""
    if credential is not None and agent in ('claude', 'codex'):
        raise ValueError('Choose a supported Antigravity credential.')
    if agent == 'claude':
        command = 'claude'
        if model is not None:
            command += f' --model {shlex.quote(model)}'
        if effort is not None:
            command += f' --effort {shlex.quote(effort)}'
    elif agent == 'codex':
        _check_profile(profile)
        command = 'codex' + (f' -p {shlex.quote(profile)}' if profile is not None else '')
        if model is not None:
            command += f' -m {shlex.quote(model)}'
        if effort is not None:
            command += f' -c {shlex.quote("model_reasoning_effort=" + effort)}'
        if agent_started:
            command += ' -c notice.hide_rate_limit_model_nudge=true'
        if pictures is not None:
            # Codex splits the value at commas. The "=" is needed: "--image FILE" would take the prompt as a picture too.
            command += f' --image="$(cat {shlex.quote(str(pictures))})"'
    elif agent == 'antigravity':
        command = antigravity_command(credential, mode=agy_mode, full_auto=agy_full_auto(),
                                      hooks_dir=hooks_dir, extra_settings=agy_settings, home=agy_home,
                                      agy_binary=agy_binary)
        if model is not None:
            command += f' --model {shlex.quote(model)}'
        if effort is not None:
            command += f' --effort {shlex.quote(effort)}'
        command += ' -i'
    else:
        raise ValueError('Choose a supported agent.')
    return command + f' "$(cat {shlex.quote(str(path))})"'


SOURCE_CHANGED = ('The tab that this review belongs to closed or changed its chat while the new tab started. '
                  'Tether closed the new tab.')


@contextmanager
def starting(pane, send_lock):
    """Wait for a new host without the send lock: that takes up to 28 s, and every chat send waits for the lock (B1796).
    The lease keeps other writes away from this pane meanwhile."""
    if send_lock is None:
        yield
        return
    # No time limit: the lease must last until this has the lock again, however long that takes. It always ends below.
    lease = pane_transition.claim(pane, pane_transition.STARTING, float('inf'))
    try:
        with send_lock.released():
            yield
    finally:
        lease.release()


def start(entry, body, folder, run=subprocess.run, recent=lambda: [], *, cwd=None, worktree=None, owner=None, group=None,
          name=None, by_user=False, detached=False, entries=None, worktree_handle=None, deadline=None,
          launch_info=None, send_lock=None, reread=None):
    """recent: returns source messages when context or a new reviewer needs them. name: the tab name (auto_stacks.py).
    group: None = the source tab's group; "" = Unstacked; a group id = that group (set before the launch command).
    by_user marks the tab as user-placed so auto stacks leave it alone.
    send_lock: the held SendLock. A direct start releases it while the new host gets ready.
    reread: reads the panes in a list again. A review link then needs the source tab as it was before that wait."""
    # Call after validate, under the server's send lock. Only the new pane receives input.
    agent = body['agent']
    review = normalize_review(body.get('review', False))
    context = body.get('context', False) or review == 'new'
    if cwd is not None:
        if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
            raise ValueError('Choose an absolute path to an existing directory.')
        folder = cwd
    work = None
    if agent == 'claude' and worktree is None:
        folder, work = claude_start_folder(folder)
    profile = _launch_profile(agent, body)
    _check_profile(profile)
    credential = _launch_credential(agent, entry, body)
    if review and ((entry.get('agent') == 'antigravity' and entry.get('agy_credential') == antigravity_provider.VERTEX)
                   or (agent == 'antigravity' and credential == antigravity_provider.VERTEX)):
        raise ValueError('Vertex AI test tabs cannot join review links.')
    _check_launch_model(agent, body.get('model'), credential, entries=entries, run=run)
    acp = body.get('channel') == 'acp'
    if acp:
        import agy_acp
        if profile:
            import codex_acp
            raise ValueError(codex_acp.PLAN_ONLY)
        if credential not in (None, antigravity_provider.VERTEX):
            raise ValueError(agy_acp.UNSUPPORTED_CREDENTIAL)
        agy_acp.require_trusted(folder, credential=credential, agent=agent)
        start_deadline = (deadline if deadline is not None
                          else time.monotonic() + agy_acp.START_READY_TIMEOUT + agy_acp.START_PROMPT_TIMEOUT)
        if start_deadline - time.monotonic() <= 0:
            raise agy_acp.HostError(f'{agy_acp.start_name(agent)} start timed out before launching the host.')
    role = ROLES.get(body.get('role'))
    name = (name if name else body['name'].strip() if 'name' in body else
            f'{role[0]}: {source_title(entry)}'[:40] if role else
            ('Review: ' + source_title(entry))[:60] if review == 'new' else task_name(body['message']))
    if review == 'new':
        review_links.check_cap(entry['id'], helper_tabs._thread(entry))
    pane = new_window_after(entry['id'], run, cwd=folder, group=group, by_user=by_user, detached=detached)
    options = [paths.TMUX, 'set-option', '-p', '-t', pane, '@chat_name', name, ';',
               'set-option', '-p', '-t', pane, '@chat_name_at', str(int(time.time() * 1000))]
    if role:
        options += [';', 'set-option', '-p', '-t', pane, '@chat_icon', role[1],
                    ';', 'set-option', '-p', '-t', pane, '@chat_icon_by', 'tether',
                    ';', 'set-option', '-p', '-t', pane, '@tether_role', body['role']]
    elif review == 'new':
        # Tether closes a reviewer tab when its review ends (helper_close.py).
        options += [';', 'set-option', '-p', '-t', pane, '@tether_role', 'reviewer']
    if worktree is not None:
        options += [';', 'set-option', '-p', '-t', pane, '@worktree', worktree]
    if acp:
        options += [';', 'set-option', '-p', '-t', pane, '@agent_channel', 'acp']
    if 'name' not in body and not role and review != 'new':
        # A placeholder from the first prompt: the tab's AI name (tab_brief.py) may replace it once.
        options += [';', 'set-option', '-p', '-t', pane, '@chat_name_auto', name]
    run(options,
        check=True, capture_output=True, timeout=5)
    if owner is not None:
        owner = dict(owner, agent=agent)
        if owner.get('kind') == 'own':
            owner['root_pane'] = pane
        helper_tabs.write_record(pane, None, owner, run)
    recent_text = brief(recent()) if context else ''
    prompt = (reviewer_prompt(entry, body['message'], recent_text) if review == 'new' else
              prompt_text(entry, body['message'], agent, context=context, review=review == 'source', recent=recent_text))
    if work is not None:
        prompt += work_folder_text(work)
    effort = body.get('effort')
    if effort is None and review == 'new' and (agent in ('claude', 'codex')
                                               or agent == 'antigravity' and body.get('model') is None):
        effort = REVIEW_EFFORT
    if acp:
        import agy_acp
        start_head = review_scope.head(folder) if review == 'source' else None
        agy_acp.record_project_revision(pane, run=run)
        acp_full_auto, fallback_notice = False, None  # Claude and Codex start in the mode their own settings give
        if agent == 'antigravity':
            want_full_auto = agy_full_auto()
            sandbox = terminal_input._sandbox_decision(credential, want_full_auto)
            acp_full_auto = want_full_auto and sandbox['mode'] == 'auto'
            fallback_notice = antigravity_provider.default_fallback_notice(sandbox)
        if fallback_notice:
            run([paths.TMUX, 'set-option', '-p', '-t', pane, '@agy_launch_notice', fallback_notice],
                check=False, capture_output=True, timeout=5)
        command = agy_acp.host_command(
            folder, pane=pane, model=body.get('model'), effort=effort,
            full_auto=acp_full_auto, credential=credential, agent=agent,
        )
        try:
            ready_budget = min(agy_acp.START_READY_TIMEOUT, start_deadline - time.monotonic())
            if ready_budget <= 0:
                raise agy_acp.HostError(f'{agy_acp.start_name(agent)} start timed out before launching the host.')
            run([paths.TMUX, 'send-keys', '-t', pane, '-l', command], check=True, capture_output=True, timeout=5)
            run([paths.TMUX, 'send-keys', '-t', pane, 'Enter'], check=True, capture_output=True, timeout=5)
            ready_budget = min(agy_acp.START_READY_TIMEOUT, start_deadline - time.monotonic())
            if ready_budget <= 0:
                raise agy_acp.HostError(f'{agy_acp.start_name(agent)} start timed out while waiting for readiness.')
            with starting(pane, send_lock):
                sess = agy_acp.wait_ready(pane, timeout=ready_budget, run=run, agent=agent)
                prompt_budget = min(agy_acp.START_PROMPT_TIMEOUT, start_deadline - time.monotonic())
                if prompt_budget <= 0:
                    raise agy_acp.HostError(f'{agy_acp.start_name(agent)} start timed out before sending the initial prompt.')
                snap = sess.snapshot()
                reply = sess.call('prompt', timeout=prompt_budget, session=snap['session_id'], text=prompt)
            if not isinstance(reply, dict) or reply.get('ok') is not True:
                raise RuntimeError((reply.get('error') if isinstance(reply, dict) else None)
                                   or f'Could not send initial prompt to {agy_acp.start_name(agent)} host.')
            if review and reread is not None:
                source = next((row for row in reread([entry['id']]) if row['id'] == entry['id']), None)
                if (source is None or source.get('agent') != entry.get('agent')
                        or helper_tabs._thread(entry) not in (None, helper_tabs._thread(source))):
                    raise ValueError(SOURCE_CHANGED)
            if review == 'new':
                review_links.add(worker=entry['id'], reviewer=pane, reviewer_thread=snap['session_id'],
                                 name=source_title(entry), agent=entry['agent'], seen_working=True,
                                 worker_thread=helper_tabs._thread(entry))
            elif review == 'source':
                review_links.add(worker=pane, reviewer=entry['id'], reviewer_thread=helper_tabs._thread(entry),
                                 name=name, agent=agent, source=True, done_base=start_head)
        except Exception as exc:
            try:
                helper_close.close_pane(pane, run)
            except Exception as close_error:
                raise RuntimeError(f'{exc} Tether could not close the new pane ({pane}): {close_error}') from close_error
            raise
        if launch_info is not None and fallback_notice:
            launch_info['fallback_notice'] = fallback_notice
        return pane, name
    path = write_prompt(prompt)
    import agy_hooks
    agy_home = antigravity_trust.agy_home(credential) if agent == 'antigravity' else None
    hooks_dir = agy_hooks.prepare_launch(pane, run=run, home=agy_home) if agent == 'antigravity' else None
    if hooks_dir is not None and any(ord(char) < 32 or ord(char) == 127 for char in str(hooks_dir)):
        agy_hooks._warn('agy_hooks: hooks path contains control characters; launching without hooks')
        agy_hooks.clear_launch(pane, run=run)
        hooks_dir = None
    fallback_notice = None
    held = None
    try:
        start_head = review_scope.head(folder) if review == 'source' else None
        agent_started = owner is not None or review == 'new'
        agy_mode = None
        agy_settings = None
        agy_binary = None
        if agent == 'antigravity':
            # Resolve sandbox mode (including retries) BEFORE checking worktree identity and reading trust.
            sandbox = terminal_input._sandbox_decision(credential, agy_full_auto())
            agy_mode = sandbox['mode']
            fallback_notice = antigravity_provider.default_fallback_notice(sandbox)
            if fallback_notice:
                run([paths.TMUX, 'set-option', '-p', '-t', pane, '@agy_launch_notice', fallback_notice],
                    check=False, capture_output=True, timeout=5)
            if worktree_handle is None:  # B1539: an existing worktree follows the trust of its main checkout too
                worktree_handle = held = worktrees.hold(folder)
            if worktree_handle is not None:
                agy_settings = antigravity_trust.session_settings(worktree_handle, credential=credential, home=agy_home) or None
                agy_binary = antigravity_trust.session_binary(agy_settings)
        command = launch_command(entry, agent, path, name, context=context, profile=profile, model=body.get('model'),
                                 effort=effort, credential=credential,
                                 agent_started=agent_started, hooks_dir=hooks_dir,
                                 pictures=write_pictures(agent, body['message']),
                                 **({'agy_settings': agy_settings} if agy_settings else {}),
                                 **({'agy_binary': agy_binary} if agy_binary else {}),
                                 **({'agy_home': agy_home, 'agy_mode': agy_mode} if agent == 'antigravity' else {}))
        # Final identity re-check immediately before send-keys (after sandbox retries and all launch prep).
        if agy_settings and not antigravity_trust.verify_worktree(worktree_handle, agy_settings['trustedWorkspaces'][0]):
            command = launch_command(entry, agent, path, name, context=context, profile=profile,
                                     model=body.get('model'), effort=effort, credential=credential,
                                     agent_started=agent_started, hooks_dir=hooks_dir,
                                     agy_home=agy_home, agy_mode=agy_mode)
        # The pty buffers input even while the new shell starts.
        run([paths.TMUX, 'send-keys', '-t', pane, '-l', command], check=True, capture_output=True, timeout=5)
        run([paths.TMUX, 'send-keys', '-t', pane, 'Enter'], check=True, capture_output=True, timeout=5)
        if hooks_dir is not None:
            agy_hooks.bind_launch_process_soon(pane, hooks_dir, run=run)
        if review == 'new':
            review_links.add(worker=entry['id'], reviewer=pane, reviewer_thread=None,
                             name=source_title(entry), agent=entry['agent'], seen_working=True,
                             worker_thread=helper_tabs._thread(entry))
        elif review == 'source':
            # B1267: the new tab's first done turn asks only for a commit newer than the one it starts from.
            review_links.add(worker=pane, reviewer=entry['id'], reviewer_thread=helper_tabs._thread(entry),
                             name=name, agent=agent, source=True, done_base=start_head)
    except Exception as exc:
        if fallback_notice:
            run([paths.TMUX, 'set-option', '-p', '-u', '-t', pane, '@agy_launch_notice'],
                check=False, capture_output=True, timeout=5)
        if hooks_dir is not None:
            agy_hooks.clear_launch(pane, run=run)
        if review:
            try:
                helper_close.close_pane(pane, run)
            except Exception as close_error:
                raise RuntimeError(f'{exc} Tether could not close the new pane ({pane}): {close_error}') from close_error
        raise
    finally:
        if held is not None:
            held.close()
    if launch_info is not None and fallback_notice:
        launch_info['fallback_notice'] = fallback_notice
    return pane, name


def check_place(body):
    """The place fields of POST /mobile/api/delegate (the New tab and New stack popovers): cwd or worktree, and a stack
    id (group) or a new stack name (stack). Agent tabs use other rules: there "group" is a --stack name."""
    if 'credential' in body or 'signin' in body or 'launch_role' in body:
        raise ValueError('The sign-in for new tasks comes from Plan usage.')
    if 'cwd' in body and 'worktree' in body:
        raise ValueError('Choose a folder or a new worktree, not both.')
    if 'stack' in body and 'group' in body:
        raise ValueError('Choose a stack or a new stack name, not both.')
    if 'group' in body and not (body['group'] == '' or (isinstance(body['group'], str) and re.fullmatch(r'g[0-9a-f]{8}', body['group']))):
        raise ValueError('Choose a stack.')
    if 'stack' in body and not isinstance(body['stack'], str):
        raise ValueError('Enter a stack name.')


def first_task(value, models=None):
    """Check the optional first task and return a clean dict before creating a session."""
    if not isinstance(value, dict) or value.get('agent') not in ('claude', 'codex', 'antigravity'):
        raise ValueError('Choose Claude, Codex or Antigravity for the first task.')
    agent = value['agent']
    message = value.get('message')
    if not isinstance(message, str) or not 1 <= len(message.strip()) <= 20000:
        raise ValueError('Enter a task with 1 to 20000 characters.')
    if any(unicodedata.category(char) == 'Cc' and char not in '\n\t' for char in message):
        raise ValueError('The task contains terminal control characters.')
    model = value.get('model')
    effort = value.get('effort') if agent == 'antigravity' else None
    _check_effort(agent, model, effort)
    _check_model(agent, model, models)
    _launch_credential(agent, None)
    task = {'agent': agent, 'message': message}
    if model is not None:
        task['model'] = model
    if effort is not None:
        task['effort'] = effort
    return task


def launch_in(pane, task, run=subprocess.run, *, worktree_handle=None, launch_info=None):
    """Start the agent of a checked first task in a fresh pane (a new session's only tab). Returns the tab name."""
    import agy_hooks
    agent = task['agent']
    profile = codex_provider.launch_profile() if agent == 'codex' else None
    _check_profile(profile)
    credential = _launch_credential(agent, None)
    _check_launch_model(agent, task.get('model'), credential)
    name = task_name(task['message'])
    run([paths.TMUX, 'set-option', '-p', '-t', pane, '@chat_name', name, ';',
         'set-option', '-p', '-t', pane, '@chat_name_at', str(int(time.time() * 1000))],
        check=True, capture_output=True, timeout=5)
    path = write_prompt(task['message'].strip())
    agy_home = antigravity_trust.agy_home(credential) if agent == 'antigravity' else None
    hooks_dir = agy_hooks.prepare_launch(pane, run=run, home=agy_home) if agent == 'antigravity' else None
    if hooks_dir is not None and any(ord(char) < 32 or ord(char) == 127 for char in str(hooks_dir)):
        agy_hooks._warn('agy_hooks: hooks path contains control characters; launching without hooks')
        agy_hooks.clear_launch(pane, run=run)
        hooks_dir = None
    fallback_notice = None
    try:
        agy_mode = None
        agy_settings = None
        agy_binary = None
        if agent == 'antigravity':
            # Resolve sandbox mode (including retries) BEFORE checking worktree identity and reading trust.
            sandbox = terminal_input._sandbox_decision(credential, agy_full_auto())
            agy_mode = sandbox['mode']
            fallback_notice = antigravity_provider.default_fallback_notice(sandbox)
            if fallback_notice:
                run([paths.TMUX, 'set-option', '-p', '-t', pane, '@agy_launch_notice', fallback_notice],
                    check=False, capture_output=True, timeout=5)
            if worktree_handle is not None:
                agy_settings = antigravity_trust.session_settings(worktree_handle, credential=credential, home=agy_home) or None
                agy_binary = antigravity_trust.session_binary(agy_settings)
        command = launch_command(None, agent, path, name, profile=profile, model=task.get('model'),
                                 effort=task.get('effort'), credential=credential, hooks_dir=hooks_dir,
                                 pictures=write_pictures(agent, task['message']),
                                 **({'agy_settings': agy_settings} if agy_settings else {}),
                                 **({'agy_binary': agy_binary} if agy_binary else {}),
                                 **({'agy_home': agy_home, 'agy_mode': agy_mode} if agent == 'antigravity' else {}))
        # Final identity re-check immediately before send-keys.
        if agy_settings and not antigravity_trust.verify_worktree(worktree_handle, agy_settings['trustedWorkspaces'][0]):
            command = launch_command(None, agent, path, name, profile=profile, model=task.get('model'),
                                     effort=task.get('effort'), credential=credential, hooks_dir=hooks_dir,
                                     agy_home=agy_home, agy_mode=agy_mode)
        run([paths.TMUX, 'send-keys', '-t', pane, '-l', command], check=True, capture_output=True, timeout=5)
        run([paths.TMUX, 'send-keys', '-t', pane, 'Enter'], check=True, capture_output=True, timeout=5)
        if hooks_dir is not None:
            agy_hooks.bind_launch_process_soon(pane, hooks_dir, run=run)
    except Exception:
        if fallback_notice:
            run([paths.TMUX, 'set-option', '-p', '-u', '-t', pane, '@agy_launch_notice'],
                check=False, capture_output=True, timeout=5)
        if hooks_dir is not None:
            agy_hooks.clear_launch(pane, run=run)
        raise
    if launch_info is not None and fallback_notice:
        launch_info['fallback_notice'] = fallback_notice
    return name

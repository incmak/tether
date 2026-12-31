"""Prove which agent tabs a coordinator or helper owner can close or dismiss."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import math
import re
import subprocess
import sys
from threading import Lock
import time

import activity
import agents
import agy_acp
import attention
import audit
import auto_resume
import backlog_release
import choice_state
import codex_command_center
import crashed_tabs
import delegate
import helper_close
import helper_tabs
import injected_prompts
import needs
import pane_transition
import paths
import prefs_sync
import procinfo
import projects
import prompt_actions
import review_links
import terminal_input
import undo
import undo_store

FIRST_RUN = ('claude-trust', 'agy-trust', 'codex-command-center')
NO_AUTHORITY = 'That tab is not a helper of this tab, and this tab is not the coordinator of its session.'
ENDED = 'That session has ended. Select another tab.'
ERRORS = (*undo.CLOSE_ERRORS, projects.ProjectError)
LATE_TTL = 10 * 60
LATE_LIMIT = 64
_recent_closes = {}
_recent_lock = Lock()
_late_write_lock = Lock()


@dataclass(frozen=True)
class _DraftSource:
    pane: str
    title: str
    thread: str | None
    caller: str
    caller_name: str
    role: str


@dataclass
class _RecentClose:
    at: float
    project: str | None
    source: _DraftSource
    scope: list
    web: str


def handles(body):
    action = body.get('action')
    return action == 'dismiss' or action == 'close' and (body.get('self') is not True or 'pane' in body)


def _claude_trust(plain):
    # A Tether tab shows the shell's launch command above the card, so the card starts at its own rule row:
    # the last rule directly above "Accessing workspace:" or a 2.1.353 title. The footer check below makes the card the screen's end.
    rows = plain.splitlines()
    yes_rows = {'Accessing workspace:': 'Yes, I trust this folder', **terminal_input.CLAUDE_TRUST_CARDS}
    start = next((i for i in reversed(range(len(rows) - 1)) if re.fullmatch(r'\s*─{10,}\s*', rows[i])
                  and rows[i + 1].strip() in yes_rows), None)
    if start is None:
        return False
    title = rows[start + 1].strip()
    card = terminal_input.approval('\n'.join(rows[start:]), claude=True)
    return (card and card['_trust'] and card['actionable']
            and card['text'].startswith(title + '\n')
            and card['_footer'] == 'Enter to confirm · Esc to cancel'
            and len(card['options']) == 2
            and {option['text'] for option in card['options']} == {'No, exit', yes_rows[title]})


def _agy_trust(plain):
    # Agy draws the card on its own screen (B1539): the card's title is the first row, and only the footer and, since
    # 1.6, one status row follow the options.
    rows = [row.strip() for row in plain.splitlines() if row.strip()]
    if not rows or rows[0] != 'Accessing workspace:':
        return False
    card = terminal_input.approval(plain)
    if not (card and card['_trust'] and card['actionable']
            and [option['text'].strip() for option in card['options']] == ['Yes, I trust this folder', 'No, exit']
            and 'Do you trust the contents of this project?' in ' '.join(card['text'].split())):
        return False
    last = next((i for i, row in enumerate(rows) if row in ('No, exit', '> No, exit')), None)
    if last is None:
        return False
    tail = rows[last + 1:]
    return (tail[:1] in (['↑/↓ Navigate · enter Confirm'], ['↑/↓ navigate · enter confirm'])
            and (len(tail) == 1 or len(tail) == 2 and ' · ' in tail[1]))


def stuck_screen(entry, styled):
    plain = prompt_actions.plain(styled)
    agent = entry['agent']
    if agent == 'claude' and _claude_trust(plain):
        kind = 'claude-trust'
    elif agent == 'antigravity' and _agy_trust(plain):
        kind = 'agy-trust'
    elif agent == 'codex' and (center := codex_command_center.parse(styled, allow_clipped=True)) and (
            center['state'] == 'list' and center['back'] is False):
        kind = 'codex-command-center'
    elif agent == 'codex' and (prompt := choice_state.numbered_prompt(styled, 'codex')) and (
            terminal_input.verified_numbered_menu(entry, styled, dialog=prompt['dialog'])):
        kind = 'codex-' + prompt['dialog']
    else:
        return None
    return {'kind': kind, 'digest': helper_tabs.digest(plain)}


def _screen_refusal(entry, version):
    agent = {'claude': 'Claude Code', 'codex': 'Codex', 'antigravity': 'Antigravity'}.get(entry['agent'], entry['agent'])
    return (f'Tether cannot verify this screen in {agent} {version or "(version unknown)"}. '
            'It was checked against Claude Code 2.1.353, Codex 0.172.0 and Antigravity 1.6.7.')


def _agent_exited(target, run):
    """Discovery and tmux show a shell, and a fresh process table shows no child of that shell."""
    if target.get('agent') != 'shell' or target.get('sleeping'):
        return False
    try:
        result = run([paths.TMUX, 'display-message', '-p', '-t', target['id'],
                      '#{pane_id}\t#{pane_pid}\t#{pane_current_command}'],
                     capture_output=True, text=True, timeout=5)
        pane, pid, command = result.stdout.rstrip('\n').split('\t')
        if result.returncode or pane != target['id'] or command not in crashed_tabs.SHELLS or not pid.isdigit():
            return False
        pid = int(pid)
        if pid != target.get('pane_pid'):
            return False
        return crashed_tabs.idle_shell(pid, procinfo.table(run=run, fresh=True, strict=True))
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def authority(caller, target, entries, record, run, *, via, action):
    import coordinator  # coordinator.act also uses this module

    pane, source = target['id'], caller['id']
    if pane == source:
        raise ValueError('To close this tab when the user asks, run `close --self`.' if via == 'owner' and action == 'close'
                         else 'That is this tab.')
    if target.get('coordinator') in coordinator.MODES:
        raise ValueError('That tab is a coordinator. Release its coordinator role first.')
    if via == 'coordinator':
        session = caller.get('tmux_session')
        if not session or source not in coordinator.marks(entries) or target.get('tmux_session') != session:
            raise ValueError(NO_AUTHORITY)
        for worker, reviewers in review_links.reviewed_by().items():
            if pane in reviewers:
                raise ValueError(f'That tab is a reviewer. The worker or Mak must end the review with '
                                 f'`agent_tab_cli.py stop --worker {worker} --reviewer {pane}` first.')
        return 'coordinator'
    if caller.get('agent') in helper_tabs.AGENTS and record and record['owner_pane'] == source:
        helper_tabs.check(source, caller, target, record, run, pane=pane)
        return 'owner'
    if action == 'close':
        # Keep the existing close command for a reviewer of this conversation.
        linked = review_links.linked_worker_threads(pane, source, helper_tabs.verified_thread(caller))
        if linked:
            thread = helper_tabs.verified_thread(target)
            if thread and linked - {None, thread}:
                raise helper_tabs.Stale('That tab changed conversations since your review started.')
            if thread:
                return 'reviewer'
    raise ValueError(NO_AUTHORITY)


def _ready(caller, target):
    for entry in (caller, target):
        pane_transition.check(entry['id'])
        if entry.get('sleeping'):
            raise pane_transition.Conflict('This tab is asleep. Wake it first.')


def close_case(target, info, screen, record, run, *, server, role, timeline, last_turn, user_prompt_at, watching, version):
    pane = target['id']
    if screen == 'codex-app-signin':
        raise RuntimeError(f"That tab shows Codex's app sign-in dialog. Run dismiss --pane {pane} first.")
    if screen == 'codex-rate-nudge':
        raise RuntimeError("That tab shows Codex's rate-limit model question again. Try close again.")
    # The coordinator never closes a tab while someone views it. An owner keeps its earlier close.
    if role == 'coordinator' and watching(pane):
        raise RuntimeError('Someone views that tab now. Try again later.')
    if info['state'] == 'Working':
        raise RuntimeError('That tab is working. Close it after its work is done.')
    if reason := helper_close.background_work_reason(info, target):
        raise RuntimeError(reason)
    if (target.get('codex_unresolved') or target.get('codex_candidates')) and not (
            # The first-run command center comes before any session: another client's thread of another folder,
            # loaded in the shared daemon, is not this pane's conversation (B1374).
            screen == 'codex-command-center' and agents.foreign_candidates_only(target, run)):
        raise RuntimeError('That tab already has a conversation.')
    if target['agent'] == 'shell':
        # Moving a regular tab can create a placement record with the tab itself as opener.
        if not record or record['owner_pane'] == pane:
            raise RuntimeError('That shell has no Tether helper start record.')
        if auto_resume.pending_for_pane(pane, server):
            raise pane_transition.Conflict('That tab has a pending resume.')
        if not _agent_exited(target, run):
            raise RuntimeError('Tether cannot confirm that only an idle shell remains in that tab.')
        return 'crashed'
    if screen in FIRST_RUN:
        if helper_tabs._thread(target) is not None:
            raise RuntimeError('That tab already has a conversation.')
        return 'first-run'
    thread = helper_tabs.verified_thread(target)
    if info['state'] in ('Approval', 'Input needed'):
        raise RuntimeError('That tab waits on a prompt that Tether does not close. ' + _screen_refusal(target, version))
    if info['state'] != 'Idle' or not thread:
        raise RuntimeError("Tether cannot confirm that tab's conversation and idle state right now. Try again in a moment.")
    # Owners and linked reviewers could already close a quiet, verified conversation on request.
    if role == 'coordinator' and not _finished(target, info, run, timeline, last_turn, user_prompt_at):
        raise RuntimeError('Tether cannot confirm that tab finished without a question for the user.')
    return 'idle'


def _finished(target, info, run, timeline, last_turn, user_prompt_at):
    pane = target['id']
    if needs.summary(info):
        return False
    options = helper_tabs.read_panes(run).get(pane)
    try:
        user_at = user_prompt_at(target)
        if options and options.done == helper_tabs.verified_thread(target):
            done_at = float(options.done_at)
            if math.isfinite(done_at) and user_at <= done_at:
                return True
        # agy's transcript has no end-of-turn record; an ACP host knows how the last turn ended (B1477).
        acp = target.get('agent_channel') == 'acp'
        finished = agy_acp.finished_at(target) if acp else timeline(pane).get('finished')
        final = last_turn(target)
        if finished is None and not acp:
            # A Tether restart loses the finish time. The transcript keeps the time of the completed turn's reply (B1984).
            finished = activity.stamp(final.get('time')) or None
        if type(finished) not in (int, float) or not (math.isfinite(finished) and user_at <= finished):
            return False
        reply = final.get('text') or ''
    except (injected_prompts.ReceiptsUnreadable, ValueError, TypeError, OverflowError):
        return False
    return bool(reply.strip()) and attention.reply_ask(reply)[0] != 'yes'


def draft_scope(target, record=None):
    """The _web_draft scope of the tab's current chat: its thread, or the keys it used before it had one."""
    pane, agent = target['id'], target['agent']
    scope = [[pane, None, agent]]
    if thread := helper_tabs._thread(target):
        scope.append([pane, thread])
    pending = target.get('pending_thread')
    if not pending and target.get('writable') and agent != 'shell':
        owner, started = target.get('owner_pid'), target.get('process_start')
        if owner and started:  # chat_payload exposes the process key even after the first thread arrives.
            pending = agents.pending_thread(owner, started)
    if pending:
        scope.append([pane, pending])
    launched = (record or {}).get('agent')
    if agent == 'shell' and launched in helper_tabs.AGENTS:
        scope.append([pane, None, launched])
    return scope


def _read_web_draft(pane, web_draft, **kwargs):
    try:
        web = web_draft(pane, **kwargs)
        if not isinstance(web, str):
            raise ValueError('Invalid message-box draft.')
    except ERRORS as exc:
        raise RuntimeError('Tether could not read the unsent drafts in the Tether message box.') from exc
    return web


def _drafts(target, case, styled, run, web_draft, version, pane_width=None):
    try:
        # pane_width comes from the same capture, so a Codex frame binds this screen (B1323).
        # An ACP tab has no terminal composer: its only draft is the Tether message box (B1477).
        rows = (terminal_input._captured_draft(target, run, styled, read_only=True, exact=True, pane_width=pane_width)
                if case == 'idle' and target.get('agent_channel') != 'acp' else [])
    except terminal_input.DraftError as exc:
        raise RuntimeError('That tab has an unsent terminal draft that Tether cannot copy exactly, '
                           'so the tab stays open.') from exc
    except ERRORS as exc:
        raise RuntimeError('Tether could not read the unsent drafts. ' + _screen_refusal(target, version)) from exc
    return '\n'.join(rows), _read_web_draft(target['id'], web_draft)


def _save_drafts(project, source, reason, drafts, write_note, clock, *, late=False):
    if not project:
        raise ValueError('No session project.')
    when = datetime.fromtimestamp(clock(), timezone.utc)
    suffix = f'-{when:%f}-late' if late else ''
    name = f'unsent-draft-{source.pane[1:]}-{when:%Y%m%d-%H%M%S}{suffix}.md'
    text = (f'# Unsent draft from tab {source.title}\n\n'
            f'Close requested by {source.caller_name} ({source.caller}, {source.role}).\n'
            f'Reason: {reason}.\nWhen: {when.isoformat(timespec="seconds")}.\n'
            f'Pane: {source.pane}.\nConversation: {source.thread or "none"}.\n')
    for label, draft in zip(('Terminal draft', 'Tether message-box draft'), drafts):
        if draft.strip():
            fence = '`' * max(3, 1 + max(map(len, re.findall(r'`+', draft)), default=0))
            text += f'\n## {label}\n\n{fence}text\n{draft}\n{fence}\n'
    # write_note takes the project's note_write_lock and refuses to replace an existing note.
    write_note(project, name, text)
    return name


def _expire_closes(now):
    for pane, closed in list(_recent_closes.items()):
        if now - closed.at >= LATE_TTL:
            del _recent_closes[pane]


def _remember_close(project, source, scope, web):
    with _recent_lock:
        now = time.monotonic()
        _expire_closes(now)
        _recent_closes.pop(source.pane, None)
        if len(_recent_closes) >= LATE_LIMIT:
            del _recent_closes[next(iter(_recent_closes))]
        _recent_closes[source.pane] = _RecentClose(now, project, source, scope, web)


def late_drafts(*, read, run, clock=time.time):
    """Save changed drafts after prefs commits, without holding its lock during note writes."""
    # Concurrent prefs requests can see the same draft. Serialize the read and save without blocking close tracking.
    with _late_write_lock:
        with _recent_lock:
            _expire_closes(time.monotonic())
            closed_panes = list(_recent_closes.items())
        if not closed_panes:
            return
        try:
            args = [paths.TMUX, 'list-panes', '-a', '-F', '#{pane_id}']
            result = run(args, capture_output=True, text=True, timeout=5)
            if result.returncode and not auto_resume._no_server(result):
                result.check_returncode()
            live = set(result.stdout.splitlines())
            if not all(helper_tabs.PANE.fullmatch(pane) for pane in live):
                raise RuntimeError('Invalid tmux pane list.')
        except Exception as exc:
            print(f'Could not check panes for late browser drafts: {exc}', file=sys.stderr)
            return
        for pane, closed in closed_panes:
            if pane in live:
                continue
            try:
                source = closed.source
                web = read(pane, scope=closed.scope)
                if not web.strip() or web == closed.web:
                    continue
                with _recent_lock:
                    if _recent_closes.get(pane) is not closed or time.monotonic() - closed.at >= LATE_TTL:
                        continue
                reason = 'late browser draft after close'
                note = _save_drafts(closed.project, source, reason, ('', web), projects.write_note, clock, late=True)
                closed.web = web
                audit.record('tab.tidy', f'Saved a late browser draft for {pane}', project=closed.project,
                             action='close', outcome='late-draft', case=reason, caller=source.caller,
                             target=pane, authority=source.role, note=note)
            except Exception as exc:
                print(f'Could not save late browser draft for {pane}: {exc}', file=sys.stderr)


def _tab_identity(entry):
    return helper_close.close_identity(entry), entry.get('thread'), entry.get('transcript'), entry.get('pending_conversation')


def _capture_screen(target, run, capture, detail):
    options = {'join_wrapped': True} if target['agent'] == 'antigravity' else {}
    if target['agent'] == 'codex':
        options = {'draft_width': True}  # the Codex frame rules must span this capture's pane width (B1323)
    styled = capture(target, run, styled=True, **options)
    detail['pane_width'] = None
    if target['agent'] == 'codex':
        styled, detail['pane_width'] = terminal_input.split_pane_width(styled)
    screen = stuck_screen(target, styled)
    detail.update(screen=screen['kind'] if screen else None,
                  digest=screen['digest'] if screen else helper_tabs.digest(prompt_actions.plain(styled)))
    return styled


@contextmanager
def _hold_resume():
    # Sleep takes the transition lock before SEND_LOCK. While holding SEND_LOCK, never wait for it.
    if not auto_resume.transition_lock.acquire(blocking=False):
        raise pane_transition.Conflict('Tether is resuming or changing a tab. Try again in a moment.')
    try:
        yield
    finally:
        auto_resume.transition_lock.release()


@contextmanager
def _hold_prefs():
    if not prefs_sync.LOCK.acquire(timeout=2):
        raise helper_tabs.Stale('Tether is saving a draft for that tab. Try again.')
    try:
        yield
    finally:
        prefs_sync.LOCK.release()


def _audit_start(detail):
    if audit.record('tab.tidy', f'Tab {detail["action"]} started for {detail["target"]}',
                    **dict(detail, outcome='started')) is None:
        raise RuntimeError('Tether could not write the audit record, so it made no change.')


@backlog_release.budget()
def close(caller, target, record, role, detail, *, fresh, run, status, capture, timeline, last_turn,
          user_prompt_at, watching, web_draft, write_note, clock):
    pane = target['id']
    kind, server = auto_resume.server_id(run=run)
    if kind != 'up':
        raise helper_tabs.Stale('Tether cannot confirm the tmux server.')
    caller_identity, target_identity = _tab_identity(caller), _tab_identity(target)

    def close_status(entry):
        info = status(entry)
        return dict(info, state='Shell') if entry['agent'] == 'shell' else info

    def inspect(target, info, record):
        styled = _capture_screen(target, run, capture, detail)
        case = close_case(target, info, detail['screen'], record, run, server=server, role=role, timeline=timeline,
                          last_turn=last_turn, user_prompt_at=user_prompt_at, watching=watching,
                          version=detail['version'])
        return case, styled

    info = close_status(target)
    case, styled = inspect(target, info, record)
    detail['case'] = case
    digest = detail['digest']
    scope = draft_scope(target, record)
    scoped_web = _read_web_draft(pane, web_draft, scope=scope)
    drafts = _drafts(target, case, styled, run, web_draft, detail['version'], detail['pane_width'])
    title = delegate.source_title(target, fallback=pane)
    who = helper_tabs.visible_name(caller) or caller['id']
    source = _DraftSource(pane, ' '.join(title.splitlines()), helper_tabs._thread(target),
                          caller['id'], ' '.join(who.splitlines()), role)
    have_draft = any(draft.strip() for draft in drafts)
    _audit_start(detail)
    project = None
    try:
        project, _ = projects.session_project(target.get('tmux_session'), run, create=False)
        if have_draft:
            detail['note'] = _save_drafts(project, source, case, drafts, write_note, clock)
    except ERRORS as exc:
        if have_draft:
            raise RuntimeError('Tether could not save the unsent drafts in the session project. The tab stays open.') from exc
    saved = undo.capture_safe(pane, run, [target])
    title = (saved or {}).get('name') or title

    def recheck(entries, current, info):
        live_caller = next((entry for entry in entries if entry['id'] == caller['id']), None)
        try:
            exists, live_record = helper_tabs.load(pane, run)
            if (live_caller is None or _tab_identity(live_caller) != caller_identity
                    or _tab_identity(current) != target_identity or not exists or live_record != record):
                raise helper_tabs.Stale('The caller or target tab changed. Try again.')
            _ready(live_caller, current)
            live_role = authority(live_caller, current, entries, live_record, run,
                                  via='coordinator' if role == 'coordinator' else 'owner', action='close')
            live_case, live_styled = inspect(current, info, live_record)
            if (live_case != case or digest != detail['digest'] or live_role != role
                    or draft_scope(current, live_record) != scope
                    or _drafts(current, live_case, live_styled, run, web_draft, detail['version'],
                               detail['pane_width']) != drafts
                    or _read_web_draft(pane, web_draft, scope=scope) != scoped_web):
                raise helper_tabs.Stale('The tab or its drafts changed. Check the tab before closing it.')
        except ERRORS as exc:
            raise helper_tabs.Stale(str(exc)) from exc

    remembered = False

    def remember_close():
        nonlocal remembered
        if not remembered:
            _remember_close(project, source, scope, scoped_web)
            remembered = True

    @contextmanager
    def hold():
        with _hold_prefs():
            yield
            # Register the close before a prefs save can arrive after the kill.
            remember_close()

    def guarded_close():
        helper_close.close_matching_pane(pane, run, expected=helper_close.close_identity(target),
                                        bucket=helper_close.close_bucket(info, target), server=server, fresh=fresh,
                                        status=close_status, recheck=recheck, hold=hold)

    try:
        undo.close_tab(pane, run, saved, title, close=guarded_close, server=server)
    except undo.CloseInterrupted as exc:
        if exc.members:
            remember_close()
            detail['outcome'] = 'done'
            audit.record('tab.close', f'Closed tab {title}', pane=pane)
        elif exc.unknown:
            detail['outcome'] = 'unknown'
        raise
    remember_close()
    audit.record('tab.close', f'Closed tab {title}', pane=pane)
    return {'closed': pane}


def dismiss(target, detail, *, run, capture, screen_write, body):
    pane = target['id']
    kind, server = auto_resume.server_id(run=run)
    if kind != 'up':
        raise helper_tabs.Stale('Tether cannot confirm the tmux server.')
    send_key = auto_resume._bound(run, server)
    with screen_write(target, body):
        pane_transition.check(pane)
        styled = _capture_screen(target, run, capture, detail)
        dialog = DIALOGS.get(detail['screen'])
        detail['case'] = detail['screen'] if dialog else 'codex-app-signin'
        if dialog is None or not target.get('writable'):
            raise RuntimeError(_screen_refusal(target, detail['version']))
        menu = terminal_input.verified_numbered_menu(target, styled, dialog=dialog)
        revision = terminal_input.menu_digest(menu)
        choice, label = terminal_input.DIALOGS[dialog]
        key_attempted = False

        def menu_run(args, **kwargs):
            nonlocal key_attempted
            if args[1] != 'send-keys':
                return run(args, **kwargs)
            previous = key_attempted
            key_attempted = True  # a failed tmux acknowledgement can still mean the key was sent
            try:
                return send_key(args, **kwargs)
            except auto_resume.ServerChanged as exc:
                key_attempted = previous or exc.may_have_run
                raise

        _audit_start(detail)
        try:
            terminal_input.menu_choose(target, choice, label=label, revision=revision, run=menu_run, dialog=dialog)
        except auto_resume.ServerChanged as exc:
            if key_attempted:
                detail['outcome'] = 'unknown'
            raise helper_tabs.Stale('The tmux server changed. Check the tab again.') from exc
        except Exception as exc:
            if key_attempted or not isinstance(exc, (terminal_input.MenuChanged, ValueError)):
                detail['outcome'] = 'unknown'
            if isinstance(exc, terminal_input.MenuChanged):
                raise terminal_input.MenuChanged(_screen_refusal(target, detail['version'])) from exc
            raise
    attention.STORE.clear(pane, target.get('thread'))
    return {'accepted': True}


# Screens that dismiss may answer, by stuck_screen kind: the terminal_input.DIALOGS name.
DIALOGS = {'codex-app-signin': 'app-signin', 'codex-rate-nudge': 'rate-nudge'}
NUDGE_WAIT = 5  # seconds for Codex to show its input box after "Keep current model"


def _pass_rate_nudge(caller, target, detail, *, record, role, via, run, capture, screen_write, body, fresh, status, sleep,
                     timeline, last_turn, user_prompt_at, watching):
    """Before a close: on Codex's rate-limit model question (B1214), pick "Keep current model", the choice that changes
    nothing, then wait for the idle input box so the normal close reads its draft exactly. Returns the current target.
    Any other screen: no key, the same target."""
    _capture_screen(target, run, capture, detail)
    if detail['screen'] != 'codex-rate-nudge':
        return target
    entries = fresh()  # the rest of the list is from before the lock, and a key press cannot be taken back
    current, live_caller = (next((entry for entry in entries if entry['id'] == tab['id']), None)
                            for tab in (target, caller))
    exists, live_record = helper_tabs.load(target['id'], run)
    if (current is None or live_caller is None or _tab_identity(current) != _tab_identity(target)
            or _tab_identity(live_caller) != _tab_identity(caller) or not exists or live_record != record):
        raise helper_tabs.Stale('The tab changed. Check the tab before closing it.')
    if authority(live_caller, current, entries, record, run, via=via, action='close') != role:
        raise helper_tabs.Stale('The tab changed. Check the tab before closing it.')
    target = current
    # A close that will refuse must not write to the terminal. Run every close check that needs no screen first, as if
    # the question were gone: the viewer, the conversation, and the coordinator's finished check. close() runs them
    # all again on the idle screen.
    close_case(target, {'state': 'Idle'}, None, record, run, server=None, role=role, timeline=timeline,
               last_turn=last_turn, user_prompt_at=user_prompt_at, watching=watching, version=detail['version'])
    dismiss(target, detail, run=run, capture=capture, screen_write=screen_write, body=body)
    for _ in range(int(NUDGE_WAIT / .1)):
        sleep(.1)
        current = next((entry for entry in fresh() if entry['id'] == target['id']), None)
        if current is None:
            raise ValueError(ENDED)
        if status(current).get('state') == 'Idle':
            return current
    raise RuntimeError('Tether picked "Keep current model" in that tab, but its input box did not come back. '
                       'Try close again.')


def act(body, *, via, lock, fresh, run, status, timeline, last_turn, user_prompt_at, watching, web_draft, screen_write,
        capture=None, write_note=None, clock=time.time, sleep=time.sleep, reread=None):
    """reread(entries, panes): the list with those panes read again (server.reread_tabs)."""
    pane = helper_tabs._pane(body)
    action, source = body['action'], body.get('session')
    detail = dict(action=action, outcome='refused', case=None, screen=None, digest=None, caller=source,
                  target=pane, authority=None, agent=None, version=None, note=None, error=None)
    try:
        # close() reads the list again right before the kill and compares both tabs with this one, so this scan of
        # every tab does not need the lock, which every chat send waits for (B1796). dismiss() has no second read.
        # Only the two tabs are read again under the lock: a close that will refuse must not save a draft note.
        listed = fresh() if action == 'close' else None
        with lock, ExitStack() as stack:
            entries = (fresh() if listed is None else listed if reread is None
                       else reread(listed, [source, pane]))
            by_pane = {entry['id']: entry for entry in entries}
            caller, target = by_pane.get(source), by_pane.get(pane)
            if target is not None:
                detail.update(agent=target['agent'], version=terminal_input._agent_version(target))
            if caller is None or target is None:
                raise ValueError(ENDED)
            exists, record = helper_tabs.load(pane, run)
            if not exists:
                raise ValueError(ENDED)
            role = authority(caller, target, entries, record, run, via=via, action=action)
            if role in ('owner', 'coordinator'):
                detail['authority'] = role
            _ready(caller, target)
            capture = capture or terminal_input.capture
            if action == 'dismiss':
                result = dismiss(target, detail, run=run, capture=capture, screen_write=screen_write, body=body)
            else:
                if target['agent'] == 'codex':
                    target = _pass_rate_nudge(caller, target, detail, record=record, role=role, via=via, run=run, capture=capture,
                                              screen_write=screen_write, body=body, fresh=fresh, status=status,
                                              sleep=sleep, timeline=timeline, last_turn=last_turn,
                                              user_prompt_at=user_prompt_at, watching=watching)
                if via == 'owner':
                    stack.enter_context(undo_store.acting('agent', helper_tabs.visible_name(caller) or ''))
                    stack.enter_context(undo_store.step())
                if target['agent'] == 'shell':
                    stack.enter_context(_hold_resume())
                result = close(caller, target, record, role, detail, fresh=fresh, run=run, status=status,
                               capture=capture, timeline=timeline, last_turn=last_turn,
                               user_prompt_at=user_prompt_at, watching=watching,
                               web_draft=web_draft, write_note=write_note or projects.write_note, clock=clock)
            detail['outcome'] = 'done'
            return result
    except ERRORS as exc:
        detail['error'] = str(exc)
        raise
    finally:
        audit.record('tab.tidy', f'Tab {action} {detail["outcome"]} for {pane}', **detail)

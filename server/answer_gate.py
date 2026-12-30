"""Only a person's browser answers a prompt card or makes Mak's decisions (B1379).

POST_ROUTES classifies every POST route that the server dispatches (test_answer_gate checks the list against
post_routes.server_routes()):
- MAK: the route answers a prompt or presses keys that can answer one, grants or changes Mak's authority, or records
  a decision as Mak. gate() checks the caller before the route reads its body; the ROUTES subset is checked after
  the body is read instead, so that the update checks can pass for their own pane.
- AGENT: agents may call it; each row says why.
Two AGENT routes check the caller in code: message with mode 'shell' types into the shell and so into any program
that waits there (refusal() before the send), and a plain message resets a saved review cap as Mak's reply only when
from_mak() passes (the message itself still goes through). /terminal/live/ is the full interactive terminal (GET,
checked with gate() before the proxy).
Cookie, Origin and X-Codex-Mobile prove a signed-in caller, but any process of this user can read the token file
and send them. So an agent could answer its own prompt or another tab's. This gate refuses a caller that:

- names itself an agent: X-Tether-Client agent-cli, or an X-Tether-Pane or X-Tether-Hook header;
- is a process of this user inside a tmux pane (caller_pane.locate proves it from the loopback socket);
- holds a loopback socket that the lookup cannot place: no established row, an unreadable table, a socket that
  closed during the scan (503, fail closed).

A loopback socket owned by another user is a proxy and passes: Tailscale Serve forwards Mak's phone to
127.0.0.1 from tailscaled. A non-loopback peer passes too.

The update checks (claude_canary.py, codex_canary.py) answer their own test prompts. They pass only through
claude_canary.answer_grant: the caller process must be the running canary, the run must not be finished or older
than GRANT_SECONDS, and the target must be its own canary pane. They pass only on CANARY_ROUTES, the routes they
call, which all take their pane from 'session'.

Limits: this closes the easy path, not every path.
- A same-user agent can connect through Tailscale Serve or another proxy; the proxy owns the socket, so it passes.
- A process of this user outside every pane passes, for example one an agent starts through systemd-run or setsid.
- A process that changes the canary state file or tmux options can pass the canary check.
- tmux send-keys, and ttyd on its own port, reach any pane without Tether.
- A browser started inside a tmux pane is refused like an agent.
- On macOS a failed lsof lookup reads as "another user", so that request passes (B1393).
"""
import sys

import ask_bridge
import auth
import caller_pane
import claude_canary
import codex_canary
import task_tree_api

TERMINAL = '/terminal/live/'
API = '/mobile/api/'
MAK, AGENT = 'mak-only', 'agent-allowed'


def _rows(kind, reason, *names):
    return {name if name.startswith('/') else API + name: (kind, reason) for name in names}


# Every POST route: path -> (MAK or AGENT, reason). A new route fails test_answer_gate until it has a row here.
POST_ROUTES = {
    # --- mak-only ---
    **_rows(MAK, 'answers a prompt card, or presses keys in a pane that can answer one (Escape denies a prompt)',
            'approval', 'menu', 'pick', 'dialog', 'key', 'type', 'prompt-action', 'ask-answer', 'task-tree/answer',
            'mode', 'model-options', 'model', 'clear-draft', 'unqueue', 'stop-task', 'subagent-stop', 'shell'),
    **_rows(MAK, "signs an agent in, or changes its account, key or provider",
            'login/start', 'login/code', 'login/cancel', 'accounts/add-token', 'accounts/switch',
            'antigravity-provider', 'codex-provider'),
    **_rows(MAK, "grants, ends or decides access to Mak's signed-in browser, or drives the browser panel that shows it",
            'browser/signed/allow', 'browser/signed/deny', 'browser/signed/policy', 'browser/signed/dismiss',
            'browser/signed/end', 'browser/agents', 'browser/agents/setup', 'browser/ask/dismiss',
            'browser/extension/pair', 'browser/extension/revoke', 'browser/new', 'browser/close', 'browser/show',
            'browser/navigate', 'browser/history', 'browser/input', 'browser/window-view', 'browser/device',
            'browser/bookmarks/add', 'browser/bookmarks/remove'),
    **_rows(MAK, 'decides a review: grant, stall, a link that resets the round cap, or a stop',
            'review-grant', 'review-stalled', 'review-link', 'review-stop'),
    **_rows(MAK, 'answers Captain jobs, approves and merges their pull requests, opens the Captain tab and turns Captain on',
            'captain', 'captain-tab'),
    **_rows(MAK, 'changes what agents may do: autonomy, levels, gates, limits, launch flags, trust, roles, passkeys, '
                 'approval rules',
            'autonomy', 'autonomy/decisions', 'autonomy/lessons', 'autonomy/review', 'autonomy/setup', 'codex-level',
            'commit-gate', 'auto-merge', 'claude-advisor', 'roles', 'optimizations', 'codex-trust', 'passkeys',
            'approval-rules', 'coordinator-role', 'projects/instructions', 'projects/budget', 'urgent-calls', 'update'),
    **_rows(MAK, "acts with Mak's reach beyond a tab: stops processes or caps memory on the host (host-stats/action), "
                 'or opens the window that shows secret files (files/secrets)',
            'host-stats/action', 'files/secrets'),
    **_rows(MAK, "records Mak's decision: the work board (agents use `tether item`, which records the agent), "
                 'lessons, cleanup, asks, notifications, ratings, Friday sends, Done marks, undo and publishing',
            'work/answer', 'work/stage', 'work/qa', 'work/note', 'work/item', 'work/project', 'work/fix',
            'work/triage', 'work/jira', 'upkeep/ops', 'upkeep/prune', 'attention/handled', 'attention/later',
            'attention/snooze', 'attention/back', 'attention/opened', 'attention/digest', 'attention/rules',
            'push/subscribe', 'push/unsubscribe', 'push/mute', 'push/level', 'push/settings', 'feedback',
            'friday-notes/draft-send', 'outbox/discard', 'auto-resume', 'task-tree/done', 'undo', 'activity',
            'activity/publish'),
    **_rows(MAK, "Mak's Command Center routing, execution, records, and Factory goal bay organization",
            'command/route', 'command/execute', 'command/record', 'factory/goals'),
    **_rows(MAK, "Mak's personal notes, todos, and later action items (agents do not edit personal notes)",
            'projects/personal-notes'),
    # --- agent-allowed ---
    **_rows(AGENT, "an agent tool route: it proves the caller's pane itself (agent_tab_cli, agent_coordinator_cli, "
                   'agent_watch_cli, agent_outcome_cli, agent_captain_cli)',
            'agent-tab', 'coordinator', 'watches', 'outcomes', 'captain-agent'),
    **_rows(AGENT, 'an agent hook: the hook credential or HMAC proves it, and it only reports to Tether',
            'ask-hook', 'command-history/friday', 'command/friday-confirm', 'friday-think/friday-ticket', 'friday-ask/ask'),
    **_rows(AGENT, "an ordinary message to a tab (tether broadcast sends them); shell mode and the Mak's-reply cap "
                   'reset check the caller in code',
            'message', 'broadcast', 'input-draft'),
    **_rows(AGENT, 'starts, moves, names or closes tabs, which agents also do through agent-tab',
            'start', 'session', 'split', 'fork', 'continue', 'continue-preview', 'delegate', 'resume', 'restart-tab', 'tab-channel',
            'sleep', 'tmux-sessions', 'merge', 'side-shell', 'side-shell/end', 'rename', 'pane-name', 'pane-icon',
            'pane-icon/draw', 'quick-tab/start', 'quick-tab/move', 'quick-tab/route', 'task-tree/close',
            'task-tree/move', 'suggest-groups', 'suggest-name', 'tab-brief', 'task-models', 'groups/create',
            'groups/arrange', 'groups/reorder', 'groups/move', 'groups/rename', 'groups/color', 'groups/ungroup',
            'groups/close', 'groups/remove'),
    **_rows(AGENT, 'layout and look only (agent_layout_cli saves layouts)',
            'layouts', 'layouts/save', 'layouts/delete', 'layouts/generate', 'saved-layouts', 'saved-layouts/save',
            'saved-layouts/delete', 'saved-layouts/opened', 'saved-layouts/rename', 'saved-layouts/restore',
            'saved-layouts/update', 'backgrounds', 'backgrounds/upload', 'backgrounds/delete', 'backgrounds/generate',
            'app-identity', 'app-identity/upload', 'app-identity/generate', 'app-identity/apple-touch-icon.png',
            'app-identity/icon-192.png', 'app-identity/icon-512.png', 'app-identity/icon-maskable-512.png',
            'app-identity/icon-maskable.svg', 'app-identity/icon.svg', 'app-identity/index.html',
            'app-identity/manifest.webmanifest', 'shortcuts', 'ui-usage', 'ui-usage/clear', 'history/hide',
            'projects/pin', 'projects/unpin', 'projects/seen', 'browser/ack'),
    **_rows(AGENT, 'synced UI preferences; the keys in AUTHORITY_PREFS give an agent more power, and server.py '
                   'checks the caller for them', 'prefs'),
    **_rows(AGENT, "files, uploads, previews and speech: an agent of this user already reads and writes these files",
            'files/copy', 'files/delete', 'files/duplicate', 'files/mkdir', 'files/move', 'files/rename',
            'files/restore', 'files/save', 'files/upload', 'upload', 'office/open', 'file-check', 'preview',
            'dev-preview', 'dev-preview/release', 'dev-preview/stop', 'share/delete', 'share/purge', 'share/rename',
            'share/restore', 'share/to-chat', 'share/upload', 'share/uploads', 'transcribe', 'tts', 'tts/voices',
            'voice-log', 'live/agent', 'live/brief', 'live/offer', 'live/summary', 'activity/export'),
    **_rows(AGENT, 'notes, reminders, backlog and task lists, which agents keep through their own tools too',
            'reminders', 'reminders/add', 'reminders/delete', 'reminders/done', 'reminders/edit', 'reminders/reopen',
            'reminders/resolve', 'reminders/restore', 'reminders/snooze', 'projects/backlog', 'projects/backlog-add',
            'projects/backlog-start', 'projects/backlog-claim', 'projects/note', 'projects/note-delete', 'tasks/backlog', 'tasks/settings',
            'tasks/sync', 'friday-notes/hold', 'friday-notes/drop', 'friday-notes/draft',
            'friday-notes/draft-edit', 'friday-notes/draft-close', 'friday-notes/draft-asked', 'friday-think',
            'friday-think/start', 'friday-think/say', 'friday-think/close', 'friday-think/asked',
            'command-history/count', 'command-history/delete', 'factory/history'),
    **_rows(AGENT, 'reads or refreshes state, or tests a channel; it changes no decision or grant',
            'accounts/refresh', 'agent-catalog', 'push/test'),
    **_rows(AGENT, 'sign-in or pairing that carries its own proof: the password, or the one-time code from '
                   'browser/extension/pair (mak-only)',
            '/mobile/login', 'browser/extension/exchange'),
    **_rows(AGENT, 'an old page address: it only redirects to /chat/ and changes nothing', '/mobile/ui'),
    **_rows(AGENT, 'no POST action: the module answers 404 or 405', 'attention', 'attention/log', 'upkeep/ops/note',
            'friday-notes', 'friday-notes/target'),
}
# Path prefixes that a module completes with an id. A POST path under API that is in neither table is mak-only.
POST_PREFIXES = {
    **_rows(AGENT, 'a Share upload chunk, cancel or thumbnail; Share answers before the gate (share_api) and its '
                   'files belong to the same user', 'share/uploads/', 'share/thumb/'),
}
# Synced prefs that let an agent act without asking: Antigravity full auto, and Friday acting in Tether.
AUTHORITY_PREFS = frozenset({'agyFullAuto', 'fridayActs'})
# Checked after the body is read (handles()): the update checks pass here for their own pane.
ROUTES = frozenset({
    '/mobile/api/approval', '/mobile/api/menu', '/mobile/api/pick', '/mobile/api/dialog', '/mobile/api/key',
    '/mobile/api/type', '/mobile/api/prompt-action', '/mobile/api/mode', ask_bridge.ANSWER_PATH,
    task_tree_api.PREFIX + 'answer', '/mobile/api/model-options', '/mobile/api/model', '/mobile/api/login/code',
    '/mobile/api/review-grant', '/mobile/api/review-stalled'})
# Checked with gate() before the body is read: every other mak-only route, and the terminal proxy.
EARLY = frozenset(path for path, (kind, _) in POST_ROUTES.items() if kind == MAK) - ROUTES
MESSAGE = '/mobile/api/message'
# The routes the update checks call. Each one takes its target pane from body['session'] only.
CANARY_ROUTES = frozenset({'/mobile/api/approval', '/mobile/api/menu', '/mobile/api/pick', '/mobile/api/key',
                           ask_bridge.ANSWER_PATH, '/mobile/api/model-options', '/mobile/api/model'})
CANARIES = {profile.slug: profile for profile in (claude_canary.CLAUDE, codex_canary.CODEX)}
AGENT_MESSAGE = "Agents cannot answer prompts or make the user's decisions. Do this in the Tether page."
CANARY_MESSAGE = 'An update check can answer only the prompts in its own test tab.'


def handles(path, body=None):
    """True for a route that refusal() checks after the body is read."""
    return path in ROUTES or (path == MESSAGE and isinstance(body, dict) and body.get('mode') == 'shell')


def early(path):
    """True for a route that gate() checks before the body is read. A path under API with no row is mak-only, so a
    route that discovery missed fails closed for agents."""
    path = path.split('?', 1)[0]
    return path in EARLY or path.startswith(TERMINAL) or (
        path.startswith(API) and path not in POST_ROUTES and not path.startswith(tuple(POST_PREFIXES)))


def gate(handler, *, path):
    """For an early() route: send the refusal and return True, or return False when the caller may go on."""
    path = path.split('?', 1)[0]
    refused = refusal(handler, {}, path=TERMINAL if path.startswith(TERMINAL) else path)
    if refused:
        handler.respond(*refused)
    return bool(refused)


def from_mak(handler):
    """True when refusal() would let this caller answer: Mak's browser or phone. It never responds. A refusal or a
    failed lookup (503) is False, so a decision that the caller cannot prove is not recorded as Mak's."""
    return refusal(handler, {}, path=MESSAGE) is None


def _agent_headers(headers):
    return (headers.get('X-Tether-Client') == 'agent-cli'
            or any(name in headers for name in ('X-Tether-Pane', 'X-Tether-Hook', 'X-Tether-Hook-Mac')))


def refusal(handler, body, *, path, locate=None, grant=None):
    """None when the caller may answer, else (status, payload). Call it for a ROUTES path after the auth checks."""
    locate, grant = locate or caller_pane.locate, grant or claude_canary.answer_grant
    headers = handler.headers
    if _agent_headers(headers):
        return 403, {'error': AGENT_MESSAGE}
    profile = CANARIES.get(headers.get('X-Tether-Client'))
    # A served request always has its socket. Only an in-process call (a test's handler) has none to prove.
    local = getattr(handler, 'connection', None) is not None and auth.is_loopback(handler.client_address[0])
    if profile is not None and (not local or path not in CANARY_ROUTES):
        return 403, {'error': CANARY_MESSAGE}
    if not local:
        return None
    try:
        found = locate(handler)
    except caller_pane.Mismatch:
        found = None
    except caller_pane.Unknown as exc:
        print(f'caller check failed for {path}: {exc}', file=sys.stderr)
        return 503, {'error': caller_pane.UNKNOWN_MESSAGE}
    pid, pane = found or (None, None)
    if profile is not None:
        return None if pid is not None and grant(pid, body.get('session'), profile=profile) else (
            403, {'error': CANARY_MESSAGE})
    if pane is not None:
        return 403, {'error': AGENT_MESSAGE}
    return None

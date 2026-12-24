"""In-memory capabilities for tabs in the signed-in default context.

The private-context proxy cannot isolate a default context. This proxy instead owns
an explicit target set and synthesizes discovery/auto-attach for that set only.
No browser-wide auto-attach or discovery command from an agent reaches Chrome.
"""
import hashlib
import hmac
from http.server import ThreadingHTTPServer
import os
import re
import secrets
import threading
import time
from urllib.parse import quote, urlsplit

import browser
import browser_cdp as cdp
import paths


# Exact command allowlist. Unknown commands fail closed, including on child sessions.
PAGE_METHODS = {
    'Page': '''enable disable getFrameTree getNavigationHistory navigate navigateToHistoryEntry reload
        stopLoading bringToFront close captureScreenshot printToPDF getLayoutMetrics
        addScriptToEvaluateOnNewDocument removeScriptToEvaluateOnNewDocument createIsolatedWorld
        setLifecycleEventsEnabled handleJavaScriptDialog setInterceptFileChooserDialog
        getResourceTree getResourceContent setDocumentContent setWebLifecycleState''',
    'Runtime': '''enable disable evaluate callFunctionOn getProperties releaseObject releaseObjectGroup
        awaitPromise runIfWaitingForDebugger addBinding removeBinding getIsolateId compileScript runScript
        globalLexicalScopeNames discardConsoleEntries''',
    'DOM': '''enable disable getDocument getFlattenedDocument querySelector querySelectorAll describeNode
        resolveNode requestNode getBoxModel getContentQuads getNodeForLocation focus scrollIntoViewIfNeeded
        setFileInputFiles getOuterHTML setOuterHTML setAttributeValue removeAttribute
        collectClassNamesFromSubtree pushNodesByBackendIdsToFrontend requestChildNodes''',
    'Network': '''enable disable setCacheDisabled setBypassServiceWorker setExtraHTTPHeaders
        setUserAgentOverride getResponseBody getRequestPostData getCookies setBlockedURLs
        emulateNetworkConditions emulateNetworkConditionsByRule overrideNetworkState''',
    'Input': '''dispatchKeyEvent dispatchMouseEvent dispatchTouchEvent insertText imeSetComposition
        synthesizePinchGesture synthesizeScrollGesture synthesizeTapGesture setIgnoreInputEvents''',
    'Emulation': '''setDeviceMetricsOverride clearDeviceMetricsOverride setTouchEmulationEnabled
        setEmitTouchEventsForMouse setUserAgentOverride setFocusEmulationEnabled
        setEmulatedMedia setLocaleOverride setTimezoneOverride setGeolocationOverride
        clearGeolocationOverride setScriptExecutionDisabled setCPUThrottlingRate
        setDefaultBackgroundColorOverride setVirtualTimePolicy setAutomationOverride
        setIdleOverride clearIdleOverride setEmulatedVisionDeficiency setScrollbarsHidden''',
    'Fetch': '''enable disable continueRequest continueResponse fulfillRequest failRequest continueWithAuth
        getResponseBody takeResponseBodyAsStream''',
    'Log': 'enable disable clear startViolationsReport stopViolationsReport',
    'Performance': 'enable disable getMetrics',
    'Accessibility': 'enable disable getFullAXTree getPartialAXTree getRootAXNode getChildAXNodes queryAXTree',
}
PAGE_ALLOWED = {domain + '.' + method for domain, methods in PAGE_METHODS.items() for method in methods.split()}
REQUEST_SECONDS = 120
END_MESSAGES = {
    'debugger_canceled': "Chrome's debugging bar was closed.",
    'debugger_target_closed': 'Chrome closed the debugging connection to the tab. Ask again.',
    'debugger_detached': 'Chrome ended the debugging connection.',
    'tab_closed': 'The tab was closed.',
    'expired': 'The time ran out.',
    'action_stop': 'It was stopped from the Chrome extension.',
    'local_stop': 'It was stopped from the Chrome extension.',
    'tether_end': 'It was ended in Tether.',
    'connection_lost': 'Chrome disconnected.',
    'heartbeat_lost': 'Chrome disconnected.',
    'connection_changed': 'Chrome disconnected.',
    'backpressure': 'Too many commands at once.',
    'command_limit': 'Too many commands at once.',
    'stream_backpressure': 'Your Chrome sent page frames faster than Tether could take them. Update the Tether extension.',
    'stream_overflow': 'Your Chrome could not send page updates fast enough.',
    'attach_failed': 'Chrome did not allow the debugger.',
    'browser_stopped': 'The browser stopped.',
    'conversation_changed': "The agent's chat changed or ended.",
}
IDENTITY_SECONDS = 3  # How often a grant checks that its pane still runs the chat that asked.
CHAT_SECONDS = 0.25  # How often an open routed MCP socket reads the agent's own chat id (agents.live_chat).
IDENTITY_MISSES = 2  # Discovery can miss a pane once; end only after this many checks in a row disagree.
USER_END_REASONS = {'tether_end', 'action_stop', 'local_stop', 'debugger_canceled'}


def agents_allowed():
    try:
        return (paths.CONFIG / 'signed-browser-agents').read_text(encoding='utf-8', errors='replace').strip() != 'off'
    except FileNotFoundError:
        return True


def set_agents_allowed(value: bool):
    path = paths.CONFIG / 'signed-browser-agents'
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    try:
        temp.write_text('on\n' if value else 'off\n', encoding='utf-8')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def process_key(pane, identity):
    if isinstance(identity, tuple) and len(identity) == 4:
        return pane, identity[:3]
    return None


def same_chat(old, new):
    """True while the pane still runs the chat that asked. Unknown now (None) counts as the same.
    The process must match. The chat id must match only when both are known (a new chat id appears after /clear)."""
    if new is None:
        return True
    if len(old) != 4 or len(new) != 4:
        return old == new
    if old[:3] != new[:3]:
        return False
    return old[3] is None or new[3] is None or old[3] == new[3]


def is_strict_identity(identity):
    """True only for a 4-tuple (agent, pid, start, thread) with a non-empty string chat id."""
    return (isinstance(identity, tuple) and len(identity) == 4
            and isinstance(identity[3], str) and bool(identity[3]))


def strict_same_chat(old, new):
    """True only when both identities are strict 4-tuples with the same process triple and chat id."""
    return is_strict_identity(old) and is_strict_identity(new) and old[:3] == new[:3] and old[3] == new[3]


def end_message(reason):
    return END_MESSAGES.get(reason, 'Access ended.')


class EndedGrants:
    """Shared panel history, hashed capability tombstones and holds, all in memory."""
    def __init__(self, clock):
        self.clock = clock
        self.lock = threading.RLock()
        self.rows, self.tokens = [], {}
        self.holds = set()

    def _prune(self):
        now = self.clock()
        self.rows = [row for row in self.rows if now - row['at'] < 600][-20:]
        self.tokens = {key: row for key, row in self.tokens.items() if now - row['at'] < 3600}

    def record(self, grant, source, reason):
        with self.lock:
            self._prune()
            row = {key: grant.row[key] for key in ('id', 'pane', 'agent')}
            row.update(browser=source, reason=reason, message=end_message(reason), at=self.clock())
            self.tokens[hashlib.sha256(grant.token.encode()).digest()] = row
            if reason != 'tether_end':
                self.rows = (self.rows + [row])[-20:]
            key = process_key(row['pane'], grant.identity)
            if key is not None and reason in USER_END_REASONS:
                self.holds.add(key)

    def is_held(self, key):
        with self.lock:
            return key in self.holds

    def clear_hold(self, pane, identity):
        with self.lock:
            self.holds.discard(process_key(pane, identity))

    def state(self):
        with self.lock:
            self._prune()
            return [dict(row) for row in self.rows]

    def dismiss(self, ident):
        if not isinstance(ident, str):
            raise ValueError('Choose an ended grant.')
        with self.lock:
            self._prune()
            self.rows = [row for row in self.rows if row['id'] != ident]

    def lookup(self, token):
        with self.lock:
            self._prune()
            row = self.tokens.get(hashlib.sha256(token.encode()).digest())
            return dict(row) if row else None


def minutes(value):
    if type(value) is not int or not 1 <= value <= 60:
        raise ValueError('Minutes must be an integer from 1 to 60.')
    return value


class GrantLimit(ValueError):
    pass


class Grant:
    def __init__(self, request, target, duration, now, *, auto=False):
        self.row = {key: request[key] for key in ('id', 'pane', 'agent', 'reason')}
        self.row.update(tab=target, expires=now + duration * 60, auto=auto)
        self.token = secrets.token_urlsafe(32)
        self.targets = {target}
        self.extra = 0
        self.active = True
        self.end_reason = None
        self.timer = None
        self.watch = None
        self.identity = None
        self.mcp_identity = None  # Strict identity captured at grant creation only; never adopted later.
        self.mcp_strict = False
        self.direct = False  # The agent process itself gave its chat id at creation (chat_finder).
        self.chat_watched = False
        self.misses = 0
        self.emulation = {}  # Shared across reconnects and concurrent sockets; used by the p12 handoff.
        # Serialize this grant's agent commands in arrival order. End, expiry, the panel and the reader never take it.
        self.command_lock = threading.Lock()


WATCH_GRACE_SECONDS = 10  # five live-view polls: a panel open at the end still counts as watching


class Access:
    browser_id = 'server'
    page_allowed = PAGE_ALLOWED
    def __init__(self, the_browser=None, notifier=lambda *a, **k: None, agent_finder=lambda pane: 'agent',
                 clock=time.time, request_seconds=REQUEST_SECONDS, identity_finder=lambda pane: None,
                 identity_seconds=IDENTITY_SECONDS, auto=lambda: False,
                 chat_finder=lambda identity: None):
        self.browser = the_browser or browser.SIGNED_BROWSER
        if not self.browser.signed:
            raise ValueError('Signed access requires the signed-in browser.')
        self.notifier, self.agent_finder, self.clock = notifier, agent_finder, clock
        # identity_finder(pane): the chat that runs in the pane now (agent, thread, process), or None when unknown.
        # A grant belongs to the chat that asked: it ends when the pane's chat changes (/clear, a new agent) or ends.
        self.identity_finder, self.identity_seconds = identity_finder, identity_seconds
        # chat_finder(identity): the chat id the agent process shows now, read from the process with no cache, or None
        # when it gives none. identity_finder can lag /clear by a second; this cannot.
        self.chat_finder = chat_finder
        self.request_seconds = request_seconds
        self.auto = auto
        self.lock = threading.RLock()
        self.request_lock, self.request_peers = self.lock, [self]
        self.pending, self.grants, self.reserved = {}, {}, set()
        self.last_tab = {}
        self.clients = set()
        self.history = EndedGrants(clock)
        self.config = {'port': 0}
        self.httpd = self.thread = None
        self.stopped = False
        self.on_grant_started = None
        self.browser.agent_proxy = self

    def version_checked(self, product):
        pass

    def owns_context(self, context):
        return False

    def owns_target(self, target_id):
        with self.lock:
            return any(target_id in grant.targets and self.valid(grant) for grant in self.grants.values())

    def busy(self):
        with self.lock:
            return bool(self.grants)

    def create_client(self, grant, *, routed=False):
        # Call under Access.lock.
        if routed and grant.direct and not grant.chat_watched:
            grant.chat_watched = True
            threading.Thread(target=self._watch_chat, args=(grant,), daemon=True, name='signed-chat-watch').start()
        return Client(self, None, grant, routed=routed)

    def grant_for_pane(self, pane):
        """Return the live grant for pane only when it was created with a strict chat identity
        and the pane still runs that exact process triple and chat id. Never routes adopted or missing ids.
        Raises GrantPaused while such a grant is live but its chat is not confirmed."""
        if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
            return None
        candidate = None
        candidate_id = None
        expected_identity = None
        expired_clients = []
        with self.lock:
            for ident, grant in list(self.grants.items()):
                if grant.row.get('pane') != pane:
                    continue
                if not self.valid(grant):
                    self._retire(grant, 'expired')
                    expired_clients.extend(c for c in self.clients if c.grant is grant)
                    continue
                candidate = grant
                candidate_id = ident
                expected_identity = grant.mcp_identity
                break
        for client in expired_clients:
            client.revoke()
        if candidate is None or expected_identity is None:
            return None
        now_identity = self._identity(pane)
        holds = strict_same_chat(expected_identity, now_identity) and self.chat_holds(candidate)
        with self.lock:
            if self.grants.get(candidate_id) is not candidate or not self.valid(candidate):
                return None  # it ended during the check
        if not holds:
            raise cdp.GrantPaused()
        return candidate

    def has_grant(self, pane, identity, *, nonblocking=False):
        if not self.lock.acquire(blocking=not nonblocking):
            raise RuntimeError('Tether could not check signed browser access. Try again.')
        try:
            return any(self.valid(grant) and grant.row.get('pane') == pane
                       and (grant.identity is None or same_chat(grant.identity, identity))
                       for grant in self.grants.values())
        finally:
            self.lock.release()

    def availability(self):
        return (not self.stopped, 'Signed access stopped.' if self.stopped else '')

    def state(self):
        with self.lock:
            return {'requests': [dict(slot['row']) for slot in self.pending.values() if not slot['auto']],
                    'grants': [dict(grant.row) for grant in self.grants.values() if self.valid(grant)],
                    'ended': self.history.state(), 'auto': bool(self.auto())}

    def dismiss(self, ident):
        self.history.dismiss(ident)
        self.browser._bump()
        return self.state()

    def _retire(self, grant, reason):
        # Call under Access.lock. The first end wins, including a later extension echo.
        if grant.end_reason is None:
            grant.end_reason = reason if isinstance(reason, str) and reason else 'unknown'
            grant.active = False
            self.history.record(grant, self.browser_id, grant.end_reason)

    def valid(self, grant):
        return not self.stopped and grant.active and self.clock() < grant.row['expires']

    def request_binding(self):
        return None

    def _request_slot(self, reason, pane, duration, url, *, auto=False, identity=None):
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 300:
            raise ValueError('Ask text must contain 1 to 300 characters.')
        if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
            raise ValueError('A current tmux pane is required.')
        duration = minutes(duration)
        if url is not None:
            if not isinstance(url, str) or len(url) > 8192:
                raise ValueError('Invalid URL.')
            url = browser.normalize_url(url)
        row = dict(id=secrets.token_urlsafe(16), pane=pane, agent=self.agent_finder(pane), reason=reason.strip(),
                   minutes=duration, url=url, created=self.clock(), browser=self.browser_id)
        return {'row': row, 'event': threading.Event(), 'result': {'ok': False, 'reason': 'denied'},
                'deadline': time.monotonic() + self.request_seconds, 'auto': auto,
                'identity': identity if auto else self._identity(pane)}

    def _queue_request(self, slot):
        row = slot['row']
        with self.request_lock, self.lock:
            if self.stopped:
                return False
            slot['binding'] = self.request_binding()
            for peer in self.request_peers:
                with peer.lock:
                    for old in list(peer.pending.values()):
                        if old['row']['pane'] == row['pane']:
                            peer._answer(old, {'ok': False, 'reason': 'denied'})
            self.pending[row['id']] = slot
            self.browser._bump()
        return True

    def _queue_prompt(self, reason, pane, duration, url):
        slot = self._request_slot(reason, pane, duration, url)
        return slot, self._queue_request(slot)

    def _wait_for_approval(self, slot, queued):
        if not queued:
            return slot['result']
        row = slot['row']
        pane = row['pane']
        payload = {'title': 'Agent wants signed-in browser access',
                   'body': f"{row['agent']} wants to use your signed-in browser: {row['reason']}",
                   'tag': 'browser-ask-' + pane, 'session': pane, 'priority': 'urgent',
                   'url': '/mobile/#session=' + quote(pane, safe='')}
        try:
            self.notifier(payload, urgent=True)
            slot['event'].wait(max(0, slot['deadline'] - time.monotonic()))
        finally:
            with self.lock:
                if not slot['event'].is_set():
                    self._answer(slot, {'ok': False, 'reason': 'timeout'})
        return slot['result']

    def ask(self, reason, pane, duration=15, url=None):
        slot, queued = self._queue_prompt(reason, pane, duration, url)
        return self._wait_for_approval(slot, queued)

    def _identity(self, pane):
        try:
            identity = self.identity_finder(pane)
        except Exception:
            return None
        chat = self._chat(identity)
        return (*identity[:3], chat) if chat else identity

    def _chat(self, identity):
        if not isinstance(identity, tuple) or len(identity) != 4:
            return None
        try:
            return self.chat_finder(identity)
        except Exception:
            return None

    def chat_holds(self, grant):
        """False when the agent process no longer shows the chat that got the grant. A process that gave its id when the
        grant started must keep giving that id: a missing id refuses too. Without a direct id (Codex) the 3 s identity
        check decides alone."""
        return not grant.direct or self._chat(grant.mcp_identity) == grant.mcp_identity[3]

    def suspend_mcp(self, grant):
        """Close the grant's routed MCP sockets. The grant stays: only _check ends it or routes MCP again."""
        with self.lock:
            grant.mcp_strict = False
            clients = [client for client in self.clients if client.grant is grant and client.routed]
        for client in clients:
            client.disconnect_routed('Chat changed or unverified; reconnecting.')

    def _watch_chat(self, grant):
        # Each command checks the chat itself (Client._handle). This also stops page events, and it frees an idle
        # socket before the new chat's first command, so that command does not fail.
        while True:
            time.sleep(CHAT_SECONDS)
            with self.lock:
                if (self.grants.get(grant.row['id']) is not grant
                        or not any(client.grant is grant and client.routed for client in self.clients)):
                    grant.chat_watched = False
                    return
            if not self.chat_holds(grant):
                self.suspend_mcp(grant)

    def _watch(self, grant, identity):
        # Call under Access.lock when the grant starts. No identity at ask time: nothing to compare, so no watch.
        grant.identity = identity
        if identity is None:
            return
        grant.watch = threading.Timer(self.identity_seconds, self._check, args=(grant,))
        grant.watch.daemon = True
        grant.watch.start()

    def _check(self, grant):
        with self.lock:
            if self.grants.get(grant.row['id']) is not grant:
                return
            expected = grant.identity
        now = self._identity(grant.row['pane'])
        reconnect_mcp = suspend = False
        holds = self.chat_holds(grant)
        if same_chat(expected, now):
            with self.lock:
                if self.grants.get(grant.row['id']) is not grant:
                    return
                grant.misses = 0
                if (isinstance(grant.identity, tuple) and len(grant.identity) == 4
                        and not (isinstance(grant.identity[3], str) and grant.identity[3])
                        and is_strict_identity(now) and grant.identity[:3] == now[:3]):
                    # Adopted id is for the watch only: grant.mcp_identity stays None so MCP never routes it.
                    grant.identity = now
                if grant.mcp_identity is not None:
                    if holds and strict_same_chat(grant.mcp_identity, now):
                        if not grant.mcp_strict:
                            grant.mcp_strict = True
                            reconnect_mcp = True
                    else:
                        suspend = True
        else:
            with self.lock:
                if self.grants.get(grant.row['id']) is not grant:
                    return
                grant.misses += 1
                misses = grant.misses
                suspend = True
            if misses >= IDENTITY_MISSES:
                self.end(grant.row['id'], 'conversation_changed')
                return
        if suspend:
            self.suspend_mcp(grant)
        if reconnect_mcp and self.on_grant_started:
            self.on_grant_started(grant.row['pane'])
        with self.lock:
            if self.grants.get(grant.row['id']) is grant:
                self._watch(grant, grant.identity)

    def _answer(self, slot, result):
        self.pending.pop(slot['row']['id'], None)
        slot['result'] = result
        slot['event'].set()
        self.browser._bump()

    def _request(self, ident):
        slot = self.pending.get(ident) if isinstance(ident, str) else None
        if not slot or time.monotonic() >= slot['deadline'] or ident in self.reserved:
            raise ValueError('That request is no longer pending.')
        return slot

    def deny(self, ident):
        with self.lock:
            self._answer(self._request(ident), {'ok': False, 'reason': 'denied'})
        return self.state()

    def _listen(self):
        if self.httpd:
            return
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.httpd.daemon_threads = True
        self.httpd.proxy = self
        self.config['port'] = self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True, name='signed-access-http')
        self.thread.start()

    def allow(self, ident, duration=None):
        # Browser.lock serializes allow/end/handoffs, but is never taken on the CDP reader.
        with self.browser.lock:
            with self.lock:
                slot = self._request(ident)
                requested = slot['row']['minutes']
                duration = requested if duration is None else minutes(duration)
                if duration > requested:
                    raise ValueError('Allow may shorten the requested time only.')
                if len(self.grants) + len(self.reserved) >= 2:
                    raise GrantLimit('End a grant first (the limit is 2).')
                self.reserved.add(ident)
            created_target = None
            try:
                self._listen()
                pane, url = slot['row']['pane'], slot['row']['url']
                tab = self._reusable_tab(slot) if slot['auto'] else None
                if tab:
                    if url is not None:
                        self.browser.navigate(tab.target, url)
                else:
                    # Open blank, then navigate: a navigate failure must still close the new tab.
                    row = self.browser.new_tab('about:blank', 'saved')
                    created_target = row['id']
                    tab = self.browser.tab(created_target)
                    if url is not None:
                        self.browser.navigate(created_target, url)
                grant = Grant(slot['row'], tab.target, duration, self.clock(), auto=slot['auto'])
                with self.lock, self.history.lock:
                    if slot['event'].is_set() or time.monotonic() >= slot['deadline'] or self.stopped:
                        raise ValueError('That request is no longer pending.')
                    self._check_hold(slot)
                    try:
                        self._mark(grant, tab)
                        grant.timer = threading.Timer(max(0, grant.row['expires'] - self.clock()), self.end,
                                                      args=(ident, 'expired'))
                        grant.timer.daemon = True
                        grant.timer.start()
                        self.grants[ident] = grant
                        self._grant_answer(slot, grant)
                    except BaseException:
                        self.grants.pop(ident, None)
                        if grant.timer:
                            grant.timer.cancel()
                        if grant.watch:
                            grant.watch.cancel()
                        if tab.agent_client is grant:
                            tab.mode, tab.owner, tab.controller = 'saved', None, 'user'
                            tab.grant = tab.agent_client = None
                        raise
                    created_target = None
            finally:
                with self.lock:
                    self.reserved.discard(ident)
                if created_target is not None:
                    try:
                        self.browser.close_tab(created_target)
                    except (browser.BrowserError, ValueError):
                        pass  # Preserve the original failure if the tab or browser already closed.
        if self.on_grant_started and grant.mcp_identity is not None:
            self.on_grant_started(pane)
        return self.state()

    def _reusable_tab(self, slot):
        # Only the tab this agent process had, untouched since its grant ended: Mak's panel has not
        # shown it since shortly before the end, nobody typed in it, and it still shows the same page.
        # The live view sends keys straight to the display, so its 2 s poll (watched) is the only sign.
        # The whole-window view can show any tab from Chromium's tab strip, so its stamp covers all tabs.
        last = self.last_tab.get(slot['row']['pane'])
        if not last or last['key'] is None or last['key'] != process_key(slot['row']['pane'], slot['identity']):
            return None
        tab = self.browser.tabs.get(last['tab'])
        if (not tab or tab.mode != 'saved' or tab.grant is not None or tab.agent_client is not None
                or tab.viewers > 0 or tab.last_input > last['at'] or tab.url != last['url']
                or tab.watched > last['at'] - WATCH_GRACE_SECONDS
                or getattr(self.browser, 'window_watched', 0.0) > last['at'] - WATCH_GRACE_SECONDS):
            return None
        return tab

    def _check_hold(self, slot):
        # Recheck under the history lock at grant creation: End can run while the browser opens a tab.
        if slot['auto'] and self.history.is_held(process_key(slot['row']['pane'], slot['identity'])):
            raise ValueError("Mak ended this chat's signed-in access. Do not ask again unless Mak says so. "
                             "The next ask waits for Mak's Allow on the phone.")

    def _grant_answer(self, slot, grant):
        identity = slot['identity']
        grant.mcp_identity = identity if is_strict_identity(identity) else None
        grant.mcp_strict = grant.mcp_identity is not None
        grant.row['mcp'] = grant.mcp_identity is not None
        grant.direct = grant.mcp_identity is not None and self._chat(grant.mcp_identity) is not None
        self._watch(grant, identity)
        grant.row['browser'] = self.browser_id
        if not slot['auto']:
            self.history.clear_hold(grant.row['pane'], grant.identity)
        self._answer(slot, self.grant_result(grant))

    def grant_result(self, grant):
        return {'ok': True, 'browser': self.browser_id, 'cdp': self.url(grant),
                'tab': grant.row['tab'], 'expires': grant.row['expires'],
                'mcp': grant.mcp_identity is not None}

    def url(self, grant):
        return f"ws://127.0.0.1:{self.config['port']}/cdp-signed/{grant.token}"

    def _mark(self, grant, tab):
        tab.mode, tab.owner, tab.controller = 'agent', {'pane': grant.row['pane']}, 'agent'
        tab.grant = {'id': grant.row['id'], 'expires': grant.row['expires']}
        tab.agent_client = grant
        self.browser._bump()

    def end(self, ident, reason='tether_end'):
        if not isinstance(ident, str):
            raise ValueError('Choose a grant.')
        # Revoke without Browser.lock so a slow in-flight CDP call cannot delay expiry.
        with self.lock:
            grant = self.grants.pop(ident, None)
            if grant:
                self._retire(grant, reason)
                grant.timer.cancel()
                if grant.watch:
                    grant.watch.cancel()
            clients = [client for client in self.clients if client.grant is grant]
            self.browser._bump()
        for client in clients:
            client.revoke()
        with self.browser.lock:
            if grant:
                tab = self.browser.tabs.get(grant.row['tab'])
                self.last_tab[grant.row['pane']] = {
                    'tab': grant.row['tab'], 'key': process_key(grant.row['pane'], grant.identity),
                    'at': self.browser.clock(), 'url': tab.url if tab else None}
                targets = list(grant.targets)
                for target in targets:
                    tab = self.browser.tabs.get(target)
                    if tab:
                        tab.mode, tab.owner, tab.controller = 'saved', None, 'user'
                        tab.grant = tab.agent_client = None
                self.browser.agent_released(targets)
                self.browser._bump()
        return self.state()

    def browser_stopped(self):
        # Called on the pipe reader as well as Browser.stop: no CDP calls or Browser.lock here.
        with self.lock:
            grants, self.grants = list(self.grants.values()), {}
            for grant in grants:
                self._retire(grant, 'browser_stopped')
                grant.timer.cancel()
                if grant.watch:
                    grant.watch.cancel()
            for slot in list(self.pending.values()):
                # An automatic open is not Mak's refusal: tell the agent why it failed.
                self._answer(slot, {'ok': False, 'reason': 'failed', 'error': 'The signed-in browser stopped. Ask again.'}
                             if slot['auto'] else {'ok': False, 'reason': 'denied'})
            clients = list(self.clients)
        for client in clients:
            client.revoke()

    def target_event(self, method, params):
        info = params.get('targetInfo') or {}
        target = info.get('targetId') or params.get('targetId')
        with self.lock:
            grants = list(self.grants.values())
            for grant in grants:
                if not self.valid(grant):
                    continue
                if method == 'Target.targetCreated' and info.get('type') == 'page' and info.get('openerId') in grant.targets:
                    grant.targets.add(target)
                    threading.Thread(target=self.adopt, args=(grant, target, info), daemon=True,
                                     name='signed-popup-adopt').start()
                if method == 'Target.targetDestroyed' and target == grant.row['tab']:
                    self._retire(grant, 'tab_closed')
                    for client in list(self.clients):
                        if client.grant is grant:
                            client.revoke()
                    threading.Thread(target=self.end, args=(grant.row['id'], 'tab_closed'), daemon=True, name='signed-grant-end').start()
            clients = list(self.clients)
        for client in clients:
            client.target_event(method, params)
        if method == 'Target.targetDestroyed':
            with self.lock:
                for grant in grants:
                    if target != grant.row['tab']:
                        grant.targets.discard(target)

    def adopt(self, grant, target, info=None):
        with self.browser.lock:
            if not self.browser.running():
                return
            tab = self.browser.tabs.get(target)
            if not tab:
                try:
                    tab = self.browser._adopt(target, info)
                except browser.BrowserError:
                    return
            with self.lock:
                if self.valid(grant):
                    self._mark(grant, tab)
                    if info and info.get('openerId'):
                        self.browser.agent_front(target)

    def stop(self):
        self.stopped = True
        for ident in list(self.grants):
            self.end(ident, 'browser_stopped')
        self.browser_stopped()
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.thread:
            self.thread.join(timeout=2)


class Client(cdp.AgentClient):
    """Reuse errors and wire transport only; private-context routing never runs here."""
    def __init__(self, proxy, transport, grant, *, routed=False):
        super().__init__(proxy, transport, grant.row['pane'])
        self.grant = grant
        self.routed = routed
        self.emulation = grant.emulation
        self.discover = self.auto = False
        self.number = 0
        self.real_sessions = {}  # Public session ids must differ from Tether's panel sessions.

    def open(self):
        with self.proxy.lock:
            if not self.proxy.valid(self.grant):
                raise browser.BrowserError('That grant has ended.')
            if self.proxy.browser.conn is None:
                raise browser.BrowserError('The signed-in browser is not running.')
            self.conn = self.proxy.browser.conn

    def result(self, message, result=None):
        reply = {'id': message['id'], 'result': result or {}}
        if message.get('sessionId'):
            reply['sessionId'] = message['sessionId']
        if not self.closed and self.proxy.valid(self.grant):
            self.transport.message(reply)

    def info(self, target):
        info = self.conn.call('Target.getTargetInfo', {'targetId': target})['targetInfo']
        return self.clean_info(info)

    def clean_info(self, info):
        info = dict(info)
        # Chrome includes an opaque id even for the default context. Playwright requires it;
        # unknown context ids map to its persistent default context. Never expose Chrome's id.
        info['browserContextId'] = 'signed-default'
        if info.get('openerId') not in self.grant.targets:
            info.pop('openerId', None)
            info.pop('openerFrameId', None)
        return info

    def attach(self, target):
        with self.proxy.browser.lock:
            if self.closed or not self.proxy.valid(self.grant) or target not in self.grant.targets:
                raise browser.BrowserError('That grant has ended.')
            real = self.conn.call('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']
            self.number += 1
            public = f'signed-{self.number}'
            self.sessions[public], self.real_sessions[public] = target, real
            self.conn.register_sink(real, lambda event: self.event(dict(event, sessionId=public)))
            return public

    def auto_attach(self, target):
        with self.proxy.browser.lock:
            if target in self.sessions.values() or self.closed or not self.proxy.valid(self.grant):
                return
            try:
                info = self.info(target)
                session = self.attach(target)
                self.transport.message({'method': 'Target.attachedToTarget',
                                        'params': {'sessionId': session, 'targetInfo': info, 'waitingForDebugger': False}})
            except browser.BrowserError:
                pass

    def _references_allowed(self, value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in ('targetId', 'openerId') and (not isinstance(item, str) or item not in self.grant.targets):
                    return False
                if key == 'browserContextId' or key == 'sessionId' and (not isinstance(item, str) or item not in self.sessions):
                    return False
                if not self._references_allowed(item):
                    return False
        elif isinstance(value, list):
            return all(self._references_allowed(item) for item in value)
        return True

    def handle(self, message):
        with self.grant.command_lock:
            self._handle(message)

    def _handle(self, message):
        if (not isinstance(message, dict) or type(message.get('id')) is not int
                or not isinstance(message.get('method'), str) or not isinstance(message.get('params', {}), dict)):
            self.error(message if isinstance(message, dict) else {}, 'Invalid CDP request.', -32600)
            return
        if self.closed or not self.proxy.valid(self.grant):
            self.revoke()
            return
        if self.routed and not self.proxy.chat_holds(self.grant):
            self.proxy.suspend_mcp(self.grant)  # a new chat: this command must not reach Mak's signed-in tab
            return
        method, params, session = message['method'], dict(message.get('params') or {}), message.get('sessionId')
        if (session is not None and (not isinstance(session, str) or session not in self.sessions)) or not self._references_allowed(params):
            self.error(message, 'Outside this signed browser grant.')
            return
        try:
            if method == 'Target.createTarget' and not session:
                self.create_target(message, params)
            elif method.startswith('Target.'):
                with self.proxy.browser.lock:
                    self.target_command(message, method, params, session)
            elif not session and method == 'Browser.getVersion':
                if callable(getattr(self.conn, 'forward', None)):
                    self._forward_bounded(message, method, params, None, None, None)
                else:
                    self.result(message, self.conn.call(method))
            elif not session and method == 'Browser.setDownloadBehavior':
                # Playwright always sends this during connectOverCDP. Acknowledge without
                # changing Chrome's browser-wide deny policy or enabling download events.
                self.result(message)
            elif session and method in self.proxy.page_allowed:
                if method == 'Network.getCookies' and params.get('urls'):
                    raise ValueError('Cookie reads use this page only; omit urls.')
                if method == 'Page.navigate':
                    params['url'] = browser.normalize_url(params.get('url'))
                emulation = (method.startswith(('Emulation.', 'Network.emulate')) or method in browser.AGENT_EMULATION
                             or method in ('Network.setUserAgentOverride', 'Network.overrideNetworkState'))
                # Serialize emulation with the existing panel Take over / Give back path.
                with self.proxy.browser.lock:
                    if not self.proxy.valid(self.grant):
                        self.revoke()
                        return
                    target = self.sessions[session]
                    real = self.real_sessions[session]
                    tab = self.proxy.browser.tabs.get(target)
                    if self.proxy.browser_id == 'chrome' and tab and tab.controller == 'user':
                        raise ValueError('The user controls this tab. Give back control first.')
                    if emulation and tab and tab.controller == 'user':
                        raise ValueError('The user controls this tab. Give back control first.')
                    if emulation:
                        result = self.conn.call(method, params, real)
                        if method in browser.AGENT_EMULATION:
                            self.emulation.setdefault(target, {})[browser.AGENT_EMULATION[method]] = (method, params)
                        elif method == 'Network.setUserAgentOverride':
                            self.emulation.setdefault(target, {})['ua'] = ('Emulation.setUserAgentOverride', params)
                if not emulation:
                    if callable(getattr(self.conn, 'forward', None)):
                        self._forward_bounded(message, method, params, session, real, target)
                        return
                    result = self.conn.call(method, params, real)
                if method == 'Page.bringToFront':
                    self.proxy.browser.agent_front(target)
                self.result(message, result)
            else:
                self.error(message, 'Not allowed through signed browser access.', -32601)
        except (browser.BrowserError, ValueError, KeyError, TypeError) as exc:
            self.error(message, str(exc))

    def _forward_bounded(self, message, method, params, session, real, target):
        """Forward a command asynchronously with B1530's 60 s reaper (300 s for awaitPromise) and JS dialog pause."""
        outgoing = {'id': message['id'], 'method': method, 'params': params}
        if real is not None:
            outgoing['sessionId'] = real
        state = {'done': False, 'ident': None}

        def answered(reply):
            with self.lock:
                if state['done']:
                    return
                state['done'] = True
                if state['ident'] is not None:
                    self._pending.pop(state['ident'], None)
            if self.closed or not self.proxy.valid(self.grant):
                return
            if 'error' in reply:
                out = {'id': message['id'], 'error': reply['error']}
                if session:
                    out['sessionId'] = session
                if self.transport:
                    self.transport.message(out)
                return
            if method == 'Page.bringToFront' and target:
                self.proxy.browser.agent_front(target)
            self.result(message, reply.get('result'))

        def on_timeout(pipe_ident):
            cancel = getattr(self.conn, 'cancel', None)
            if callable(cancel) and not cancel(pipe_ident):
                return
            with self.lock:
                if state['done'] or self.closed:
                    return
                state['done'] = True
                transport = self.transport
            if transport:
                self.error(message, f'Tether browser timed out waiting for Chromium ({method}). Close stuck tabs or retry.')
                transport.close(1011, f'Timed out waiting for Chromium ({method}).')

        try:
            ident = self.conn.forward(outgoing, answered)
            timeout = self._timeout_for(method, params)
            if timeout and timeout > 0:
                with self.lock:
                    state['ident'] = ident
                    if not state['done'] and not self.closed:
                        if self._reaper is None:
                            self._reaper = threading.Thread(target=self._reap_timeouts, daemon=True, name='signed-cdp-timeout')
                            self._reaper.start()
                        self._pending[ident] = (self._clock() + timeout, timeout, session, method, on_timeout)
                        self._pending_wake.notify()
        except browser.BrowserError:
            with self.lock:
                state['done'] = True
                transport = self.transport
            if transport:
                transport.close(1011, 'The browser stopped.')

    def target_command(self, message, method, params, session):
        # Discovery is virtual, never Chrome's global discovery/auto-attach.
        if method == 'Target.setDiscoverTargets' and not session:
            self.discover = bool(params.get('discover'))
            if self.discover:
                for target in list(self.grant.targets):
                    self.transport.message({'method': 'Target.targetCreated', 'params': {'targetInfo': self.info(target)}})
            self.result(message)
        elif method == 'Target.setAutoAttach':
            if params.get('flatten') is not True:
                raise ValueError('Use flattened sessions.')
            if not session:
                self.auto = bool(params.get('autoAttach'))
                if self.auto:
                    for target in list(self.grant.targets):
                        self.auto_attach(target)
            self.result(message)
        elif method == 'Target.getTargets' and not session:
            self.result(message, {'targetInfos': [self.info(target) for target in list(self.grant.targets)]})
        elif method == 'Target.getBrowserContexts' and not session:
            self.result(message, {'browserContextIds': []})
        elif method == 'Target.getTargetInfo':
            target = params.get('targetId') or self.sessions.get(session) or self.grant.row['tab']
            self.result(message, {'targetInfo': self.info(target)})
        elif method == 'Target.attachToTarget' and not session and params.get('flatten') is True:
            self.result(message, {'sessionId': self.attach(params['targetId'])})
        elif method == 'Target.detachFromTarget' and not session:
            public = params['sessionId']
            real = self.real_sessions.pop(public)
            self.sessions.pop(public)
            with self.lock:
                self._rearm_session_locked(public)
            self.conn.unregister_sink(real)
            self.conn.call(method, {'sessionId': real})
            self.result(message)
        elif method in ('Target.closeTarget', 'Target.activateTarget') and not session:
            if self.proxy.browser_id == 'chrome' and self.proxy.browser.tab(params['targetId']).controller == 'user':
                raise ValueError('The user controls this tab. Give back control first.')
            result = self.conn.call(method, {'targetId': params['targetId']})
            if method == 'Target.activateTarget':
                self.proxy.browser.agent_front(params['targetId'])
            self.result(message, result)
        else:
            self.error(message, 'Not allowed through signed browser access.', -32601)

    def create_target(self, message, params):
        with self.proxy.browser.lock:
            if not self.proxy.valid(self.grant):
                raise ValueError('That grant has ended.')
            if self.grant.extra >= 2:
                raise ValueError('Extra tab limit (2) for this grant.')
            # Do not forward window/context/target switches supplied by the client.
            url = browser.normalize_url(params.get('url', 'about:blank'))
            result = self.conn.call('Target.createTarget', {'url': 'about:blank'})
            target = result['targetId']
            self.grant.extra += 1
            with self.proxy.lock:
                self.grant.targets.add(target)
            self.proxy.adopt(self.grant, target)
            self.proxy.browser.agent_front(target)
        if url != 'about:blank' and self.proxy.valid(self.grant) and not self.closed:
            self.proxy.browser.navigate(target, url)
        info = self.info(target)
        for client in list(self.proxy.clients):
            if client.grant is self.grant:
                client.target_event('Target.targetCreated', {'targetInfo': info})
        self.result(message, result)

    def target_event(self, method, params):
        if self.closed or not self.proxy.valid(self.grant):
            return
        info = params.get('targetInfo') or {}
        target = info.get('targetId') or params.get('targetId')
        if target not in self.grant.targets:
            return
        if method in ('Target.targetCreated', 'Target.targetInfoChanged') and self.discover:
            self.transport.message({'method': method, 'params': {'targetInfo': self.clean_info(info)}})
        if method == 'Target.targetCreated' and self.auto:
            threading.Thread(target=self.auto_attach, args=(target,), daemon=True, name='signed-auto-attach').start()
        if method == 'Target.targetDestroyed':
            if self.discover:
                self.transport.message({'method': method, 'params': {'targetId': target}})
            for public, attached in list(self.sessions.items()):
                if attached == target:
                    self.conn.unregister_sink(self.real_sessions.pop(public))
                    self.sessions.pop(public)
                    with self.lock:
                        self._rearm_session_locked(public)
                    self.transport.message({'method': 'Target.detachedFromTarget', 'params': {'sessionId': public, 'targetId': target}})

    def event(self, message):
        if self.closed or not self.proxy.valid(self.grant):
            return
        # No nested target sessions or global events can escape this target set.
        public = message.get('sessionId')
        method = message.get('method', '')
        if public in self.sessions and not method.startswith('Target.'):
            if method == 'Page.javascriptDialogOpening':
                with self.lock:
                    self._dialog_sessions.add(public)
            elif method == 'Page.javascriptDialogClosed':
                with self.lock:
                    self._rearm_session_locked(public)
            self.transport.message(message)

    def disconnect_routed(self, reason='Chat changed or unverified; reconnecting.'):
        """Close this routed MCP socket without retiring the underlying grant."""
        with self.lock:
            if self.closed:
                return
            self.closed = True
            self._aborted = True
            self._pending_wake.notify_all()
            transport = self.transport
        if transport:
            transport.close(1000, reason)
            abort = getattr(transport, 'abort', None)
            if abort:
                timer = threading.Timer(2, abort)
                timer.daemon = True
                timer.start()

    def revoke(self):
        with self.lock:
            if self.closed:
                return
        with self.proxy.lock:
            if self.grant.end_reason is None:
                reason = 'expired' if self.proxy.clock() >= self.grant.row['expires'] else 'unknown'
                self.proxy._retire(self.grant, reason)
        with self.lock:
            if self.closed:
                return
            self.closed = True
            self._aborted = True
            self._pending_wake.notify_all()
            transport = self.transport
        if transport:
            # The writer sends the close frame and then shuts down the socket.
            transport.close(4000, 'Access ended: ' + end_message(self.grant.end_reason))
            abort = getattr(transport, 'abort', None)
            if abort:  # A slow reader must not hold the socket open behind queued frames.
                timer = threading.Timer(2, abort)
                timer.daemon = True
                timer.start()

    def cleanup(self):
        with self.lock:
            self.closed = True
            pending_idents = list(self._pending)
            self._pending.clear()
            self._dialog_sessions.clear()
            self._pending_wake.notify_all()
        if self.conn:
            cancel = getattr(self.conn, 'cancel', None)
            if callable(cancel):
                for ident in pending_idents:
                    cancel(ident)
            for real in list(self.real_sessions.values()):
                self.conn.unregister_sink(real)
                self.conn.send('Target.detachFromTarget', {'sessionId': real})
        with self.proxy.lock:
            self.proxy.clients.discard(self)


class Handler(cdp.Handler):
    serves_proof = False  # a signed grant token is not the config token: /proof goes through route() and is refused

    def route(self):
        proxy = self.server.proxy
        parts = urlsplit(self.path)
        pieces = parts.path.split('/')
        if (parts.query or len(pieces) != 3 or pieces[1] != 'cdp-signed'
                or self.headers.get_all('Origin') is not None
                or self.headers.get_all('Host', []) != [f"127.0.0.1:{proxy.config['port']}"]):
            self.respond(403, {})
            return None
        with proxy.lock:
            self.grant = next((grant for grant in proxy.grants.values()
                               if hmac.compare_digest(grant.token.encode(), pieces[2].encode())), None)
            if self.grant and not proxy.valid(self.grant):
                proxy._retire(self.grant, 'expired')
                for client in list(proxy.clients):
                    if client.grant is self.grant:
                        client.revoke()
                self.grant = None
        if self.grant is None:
            ended = proxy.history.lookup(pieces[2])
            if ended:
                self.respond(410, {'error': 'Signed-in browser access ended: ' + ended['message'],
                                   'reason': ended['reason']})
            else:
                self.respond(404, {})
            return None
        return '/cdp'

    def create_client(self, proxy):
        return Client(proxy, None, self.grant)

    def do_POST(self):
        self.respond(405, {})

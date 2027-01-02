#!/usr/bin/env python3
"""Agent access to Tether's shared browser, using only the standard library."""
import argparse
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shlex
import sys
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit


def note():
    cli = shlex.join([sys.executable, str(Path(__file__).resolve())])
    command, status = cli + ' ask "<what you need>"', cli + ' status'
    ask_signed_cmd = cli + ' ask-signed "<why>"'
    return f'''## Tether shared browser
Tether runs one shared browser that the user can watch from desktop or phone.
- Playwright MCP already uses it. Do not pass --isolated or launch another browser.
- In scripts, connect instead of launching: Node `chromium.connectOverCDP(process.env.TETHER_CDP_URL)`, Python `p.chromium.connect_over_cdp(os.environ["TETHER_CDP_URL"])`. Use `browser.contexts[0]`. You get a private context; the user's logins are not in it.
- Limit: 3 tabs. Close tabs you no longer need.
- If the shared browser refuses after a Tether restart, run `{status}`. It says when Tether moved the browser to
  another port and prints the export for scripts. Playwright MCP keeps the old URL until the agent restarts.
- This command and the UI test helper send the token only after the listener proves that it is Tether. Playwright
  then opens its own connection, so a program that takes the port in that moment can still get the token (B1420).
- For a site that needs Mak's login, run `{ask_signed_cmd}` (`[--minutes N] [--url URL] [--browser auto|server|chrome]`), then use the browser tools as normal: this tab's Playwright MCP acts in the granted signed-in tab while the grant is live and returns to the Test browser when it ends. If it returns `"mcp":false`, use the `cdp` URL in its JSON output from a script instead.
  While a grant is live, any process in this tab using `PLAYWRIGHT_MCP_CDP_ENDPOINT` reaches that granted tab; scripts using `TETHER_CDP_URL` stay on the Test browser.
  The default (`auto`) uses the Signed-in browser on the Tether server. Use `--browser chrome` (alias `mac`)
  for Your Chrome. Scripts can also connect to the CDP URL in its JSON output.
  When Mak allows agents in Settings, it answers at once. Otherwise Mak approves on the phone.
  If this chat already has a live grant, you get that grant again with
  "reused":true: same tab and end time; --url and --minutes do not apply,
  so navigate the tab yourself.
- All tabs of the Signed-in browser share Mak's logins, so a sign-in in any of its tabs normally works in yours.
  Before you say that Mak is not signed in, run ask-signed, open the site in the granted tab and check there.
  A login page in the Test browser proves nothing: Mak's logins are never there. Your Chrome has its own logins.
  A few sites keep a login in one tab only; then ask Mak to sign in in the granted tab.
- Use signed-in access only for a task Mak asked for.
- Before a risky or destructive step, stop and ask Mak in chat, then wait for a yes: send, post or reply as Mak; pay or buy; delete; change account, security or sharing settings; accept terms. You decide what else is risky. When unsure, ask.
- "reason":"busy" means other chats hold all signed-in tabs. Tell Mak, or ask again later.
- "reason":"refused" means Tether could not prove the ask came from this tab; "error" says why.
  Run the command in this tab, not from a detached background process.
- If the signed CDP URL returns 410 or its socket closes with "Access ended":
  when the time ran out, ask again if the task still needs it.
  When Mak ended it, tell Mak and do not ask again unless Mak says so.
  After Mak ends a grant, this chat's next ask waits for Mak's Allow on the phone.
- If you need the user in the browser (2FA code, captcha, a password you must not see), run `{command}`, then wait for the user to reply in chat.
- Sign-ins: the test browser is headless. For a site that needs Mak's account, run ask-signed first, then use the browser tools as normal; Mak signs in through the panel.'''


def short_note():
    """note() for a hook output with no room for all of it: the command that prints the rest."""
    cli = shlex.join([sys.executable, str(Path(__file__).resolve())])
    return f'''## Tether shared browser
Tether runs one shared browser that the user can watch. Playwright MCP already uses it. Do not launch another browser.
Before you use a browser or ask for a sign-in, run `{cli} note` and follow the rules it prints.'''


def agy_note():
    """note() for Antigravity. Its terminal sandbox cannot reach any port on this machine and has no setting for one
    port (agy 1.5.32: the sandbox proxy refuses 127.0.0.1), so only this command asks to run outside it (B1534)."""
    cli = shlex.join([sys.executable, str(Path(__file__).resolve())])
    return note() + f'''
- Your terminal sandbox cannot reach the shared browser. Run each `{cli} ...` command above as its own run_command call with `BypassSandbox` set to true on the first try, not chained with other commands. Keep every other command in the sandbox, and use the browser tools instead of a script where you can: they already work.'''


def endpoint(cdp, action):
    url = urlsplit(cdp)
    if (url.scheme not in ('ws', 'wss', 'http', 'https') or not url.hostname
            or not url.port or url.username or url.password or url.query or url.fragment
            or not re.fullmatch(r'/cdp/[A-Za-z0-9_-]+', url.path)):
        raise ValueError('Invalid shared browser endpoint.')
    scheme = 'https' if url.scheme in ('wss', 'https') else 'http'
    return urlunsplit((scheme, url.netloc, url.path.replace('/cdp/', f'/{action}/', 1), '', ''))


def config_file():
    # server/paths.py CONFIG and server/browser_cdp.py Proxy.url are authoritative.
    home = os.environ.get('MOBILE_TMUX_HOME') or str(Path.home())
    return Path(os.environ.get('MOBILE_TMUX_CONFIG') or Path(home) / '.config/mobile-tmux') / 'agent-browser.json'


class Pinned(HTTPConnection):
    """One TCP connection to 127.0.0.1 that never opens again: the request with the token goes only on the connection
    whose listener proved the token (B1392). http.client never uses proxy settings."""

    def __init__(self, port):
        super().__init__('127.0.0.1', port, timeout=2)

    def connect(self):
        if self.auto_open != 1:
            raise OSError('The proven connection to the shared browser closed.')
        super().connect()
        self.auto_open = 0  # http.client reopens a closed connection by itself; a reopened one is not proven


def canonical(cdp):
    """The URL with host 127.0.0.1, the only host that Pinned connects to: `localhost` can resolve to ::1, where
    another program can listen. None when the URL is not a Tether URL on this machine."""
    try:
        endpoint(cdp, 'proof')  # checks the URL shape
        url = urlsplit(cdp)
        if url.scheme != 'ws' or url.hostname not in ('127.0.0.1', 'localhost') or not url.port:
            return None
        return f'ws://127.0.0.1:{url.port}{url.path}'
    except ValueError:
        return None


def proven(cdp):
    """A connection whose listener proved that it holds the URL's token, before anything sends the token there:
    it answers a fresh nonce with HMAC-SHA256(token, "<nonce>:<port>") (browser_cdp.proof, B1392). Another program
    on a freed port cannot, and a relay to Tether on another port gets the wrong port. None when it does not prove it,
    or when the URL is not in canonical() form."""
    connection = None
    try:
        if canonical(cdp) != cdp:
            return None
        url = urlsplit(cdp)
        connection = Pinned(url.port)
        nonce = secrets.token_hex(32)
        connection.request('GET', '/proof?nonce=' + nonce)
        response = connection.getresponse()
        if response.status != 200 or response.length is None or response.length > 4096:
            raise ValueError('not a proof')
        body = json.loads(response.read())
        expected = hmac.new(url.path.rsplit('/', 1)[-1].encode(), f'{nonce}:{url.port}'.encode(),
                            hashlib.sha256).hexdigest()
        if (isinstance(body, dict) and isinstance(body.get('proof'), str)
                and hmac.compare_digest(body['proof'].encode(), expected.encode()) and connection.sock is not None):
            return connection
    except (OSError, HTTPException, ValueError, UnicodeError, RecursionError):
        pass
    if connection is not None:
        connection.close()
    return None


def call(connection, cdp, action, data=None, timeout=5):
    """Send one request with the token on the proven connection. Any status outside 2xx raises HTTPError, a redirect
    too: a redirect is never followed, since its target did not prove itself."""
    url = endpoint(cdp, action)
    connection.timeout = timeout
    connection.sock.settimeout(timeout)
    headers = {'Content-Type': 'application/json'} if data is not None else {}
    connection.request('POST' if data is not None else 'GET', urlsplit(url).path, body=data, headers=headers)
    response = connection.getresponse()
    body = response.read(65537)
    if len(body) > 65536:
        raise ValueError('The shared browser response is too large.')
    if not 200 <= response.status < 300:
        raise HTTPError('[redacted]', response.status, response.reason, response.headers, io.BytesIO(body))
    return io.BytesIO(body)


def config_url(cdp):
    """The URL on the port in Tether's config, for the same token on 127.0.0.1, when it names another port."""
    try:
        url = urlsplit(cdp)
        token = url.path.rsplit('/', 1)[-1]
        if url.scheme != 'ws' or url.hostname != '127.0.0.1' or not url.port or url.path != '/cdp/' + token:
            return None
        config = json.loads(config_file().read_text())
        port = config.get('live_port', config.get('port'))
        if config.get('token') != token or type(port) is not int or not 0 < port < 65536 or port == url.port:
            return None
        return f'ws://127.0.0.1:{port}/cdp/{token}'
    except (OSError, ValueError, AttributeError):
        return None


def resolve(cdp):
    """Return (connection, url, stale): a proven connection to the tab's URL, else to the config port's URL (Tether
    moved its proxy, B1392). Both URLs have host 127.0.0.1, the host that proved itself. Return (None, None, False)
    when neither proves itself: the token is never sent then."""
    cdp = canonical(cdp)
    if not cdp:
        return None, None, False
    connection = proven(cdp)
    if connection:
        return connection, cdp, False
    moved = config_url(cdp)
    connection = moved and proven(moved)
    if connection:
        return connection, moved, True
    return None, None, False


def untrusted(cdp):
    try:
        port = urlsplit(cdp).port
    except ValueError:
        port = None
    where = f'at port {port}' if port else 'in TETHER_CDP_URL'
    # agy sets this variable for its commands; it does not say whether this one ran in the sandbox.
    hint = ('If this ran in the Antigravity sandbox, it cannot reach Tether: run this command again with BypassSandbox '
            'set to true. Otherwise ' if os.environ.get('ANTIGRAVITY_AGENT') else '')
    return (f'the shared browser {where} did not prove that it is Tether\'s, so the token was not sent. '
            f'{hint}Tether may be restarting: try again in a minute.')


def main(args=None):
    args = sys.argv[1:] if args is None else args
    if args and args[0] == 'ask-signed':
        return ask_signed(args[1:])
    if args == ['note']:
        print(note())
        return 0
    if args == ['hook']:
        try:
            sys.stdin.read()
            if os.environ.get('TETHER_CDP_URL'):
                print(json.dumps({'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': note()}}))
        except Exception:
            pass  # A SessionStart hook must never print an error or stop the agent.
        return 0
    # `url` feeds TETHER_CDP_URL="$(... url)": on failure its stdout stays empty and the message goes to stderr.
    out = sys.stderr if args == ['url'] else sys.stdout
    cdp = os.environ.get('TETHER_CDP_URL')
    if not cdp:
        print('Tether shared browser is not available in this shell.', file=out)
        return 1
    status = args == ['status']
    if not status and args != ['url'] and (len(args) != 2 or args[0] != 'ask' or not args[1].strip()):
        print('Usage: tether-browser ask "<text>" | status | url | note | hook')
        return 1
    connection, trusted, stale = resolve(cdp)
    if connection is None:
        print(('off: ' if status else '' if args == ['url'] else 'Tether browser error: ') + untrusted(cdp), file=out)
        return 1
    cdp = trusted
    if args == ['url']:
        connection.close()
        print(cdp)  # for TETHER_CDP_URL="$(... url)"; the old URL when Tether did not move
        return 0
    try:
        data = None
        if not status:
            body = {'text': args[1]}
            pane = os.environ.get('TMUX_PANE', '')
            if re.fullmatch(r'%[0-9]+', pane):
                body['pane'] = pane
            data = json.dumps(body).encode('utf-8')
        try:
            response = call(connection, cdp, 'health' if status else 'ask', data, timeout=5)
        except HTTPError as exc:
            if not status or exc.code != 503:
                raise
            response = exc
        with response:
            result = json.load(response)
        if status:
            if result.get('ok') is True:
                print('on')
                if stale:
                    print(f'TETHER_CDP_URL in this shell is stale: Tether moved the shared browser to port '
                          f'{urlsplit(cdp).port}. For scripts, run: export TETHER_CDP_URL="$({sys.executable} '
                          f'{Path(__file__).resolve()} url)". Playwright MCP keeps the old URL until this agent restarts.')
                return 0
            reason = ' '.join(str(result.get('reason') or 'unavailable').split())
            print('off: ' + reason)
            return 1
        if not isinstance(result.get('id'), str) or not result['id']:
            raise ValueError('Invalid shared browser response.')
        print('Asked the user. Wait for their reply in chat.')
        return 0
    except HTTPError as exc:
        reason = f'HTTP {exc.code}'
        if not status:
            try:
                with exc:
                    reply = json.load(exc)
                if isinstance(reply, dict) and isinstance(reply.get('error'), str):
                    error = reply['error'].replace(endpoint(cdp, 'ask'), '[redacted]').replace(cdp, '[redacted]')
                    error = error.replace(cdp.rsplit('/', 1)[-1], '[redacted]')
                    reason = ' '.join(error.split())[:300]
            except (OSError, ValueError, HTTPException, RecursionError):
                pass
    except Exception:
        reason = 'shared browser request failed'
    print(('off: ' if status else 'Tether browser error: ') + reason)
    return 1


def mcp_can_switch(cdp):
    """True when this tab's Playwright MCP uses the address that Tether routes to a grant: ?token= on the current
    port. An agent keeps the environment it started with, so an older chat can still have the /cdp/<token> form or a
    previous port. agy's MCP reads the address from Tether's config itself (agy_browser_mcp)."""
    if os.environ.get('ANTIGRAVITY_AGENT'):
        return True
    return os.environ.get('PLAYWRIGHT_MCP_CDP_ENDPOINT') == cdp.replace('/cdp/', '/cdp?token=', 1)


MCP_NOTE = ("This tab's browser tools cannot switch to the granted tab: they do not use Tether's current browser "
            'address. Use the cdp URL from a script. Restarting this tab in Tether fixes the tools.')


def ask_signed(args):
    class Parser(argparse.ArgumentParser):
        def error(self, message):
            raise ValueError(message)
    try:
        parser = Parser(add_help=False)
        parser.add_argument('text')
        parser.add_argument('--minutes', type=int, default=15)
        parser.add_argument('--url')
        parser.add_argument('--browser', type=lambda value: 'chrome' if value == 'mac' else value,
                            choices=('auto', 'chrome', 'server'), default='auto')
        values = parser.parse_args(args)
        if not values.text.strip() or not 1 <= values.minutes <= 60:
            raise ValueError('Invalid signed browser request.')
        body = {'text': values.text, 'minutes': values.minutes}
        body['browser'] = values.browser
        if values.url is not None:
            body['url'] = values.url
        pane = os.environ.get('TMUX_PANE', '')
        if re.fullmatch(r'%[0-9]+', pane):
            body['pane'] = pane
        cdp = os.environ.get('TETHER_CDP_URL', '')
        connection, trusted, _ = resolve(cdp)
        if connection is None:
            print(json.dumps({'ok': False, 'reason': 'request failed', 'error': untrusted(cdp)}, separators=(',', ':')))
            return 1
        with call(connection, trusted, 'ask-signed', json.dumps(body).encode(), timeout=125) as response:
            result = json.load(response)
        if not isinstance(result, dict) or type(result.get('ok')) is not bool:
            raise ValueError('Invalid signed browser response.')
        if result['ok']:
            if (not isinstance(result.get('cdp'), str) or not isinstance(result.get('tab'), str)
                    or type(result.get('expires')) not in (int, float)):
                raise ValueError('Invalid signed browser grant.')
            if result.get('mcp') is True and not mcp_can_switch(trusted):
                result.update(mcp=False, mcp_note=MCP_NOTE)
        elif (result.get('reason') not in ('denied', 'timeout', 'busy', 'failed')
              or 'error' in result and not isinstance(result['error'], str)):
            raise ValueError('Invalid signed browser response.')
        print(json.dumps(result, separators=(',', ':')))
        return 0 if result['ok'] else 1
    except HTTPError as exc:
        result = {'ok': False, 'reason': 'request failed'}
        try:
            with exc:
                reply = json.load(exc)
            if isinstance(reply, dict) and isinstance(reply.get('error'), str):
                result = {'ok': False, 'reason': 'refused', 'error': reply['error']}
        except (OSError, ValueError, HTTPException, RecursionError):
            pass
    except TimeoutError:
        result = {'ok': False, 'reason': 'timeout'}
    except Exception:
        result = {'ok': False, 'reason': 'request failed'}
    print(json.dumps(result, separators=(',', ':')))
    return 1


if __name__ == '__main__':
    sys.exit(main())

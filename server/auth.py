"""Sign-in for the web page.

Anyone who reaches this server can type into your agents and run shell commands, so it is never open by default:
- `token` (default): one access token, created on first run and kept in the config folder; signing in sets a cookie.
- `proxy`: a reverse proxy in front already signs people in (nginx auth_request, Tailscale serve, Cloudflare Access, ...).
  The server then only accepts connections from this machine, so nothing can reach it around the proxy.
In token mode, Tether accepts an allowed Tailscale-User-Login only from a loopback connection with a verified client
socket owner and a single remote address in X-Forwarded-For. Serve sets X-Forwarded-For to this machine's Tailscale
IP for requests that start here. Those requests need the token. Linux trusts UID 0, Tether's UID and any UIDs in
MOBILE_TMUX_TAILSCALE_UIDS. macOS can verify only Tether's own UID. Tether gives the same trust to any proxy, tunnel
or port forward that runs under a trusted UID and passes client headers to loopback. This includes ngrok,
cloudflared or an ssh -L forward under such a UID. Set MOBILE_TMUX_TAILSCALE=0 in that setup.
"""
import errno
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

import file_lock
import paths
import procinfo

MODE = os.environ.get('MOBILE_TMUX_AUTH', 'token')
COOKIE = 'mobile_tmux_session'
MAX_AGE = 30 * 86400
TOKEN_FILE = paths.CONFIG / 'token'
TAILSCALE = os.environ.get('MOBILE_TMUX_TAILSCALE', '1') != '0'
TAILSCALE_USERS_FILE = paths.CONFIG / 'tailscale-users'  # optional: one login per line; default is this machine's owner
_tailscale_status_cache = None
_tailscale_status_lock = threading.Lock()
LIMIT, WINDOW = 5, 300   # failed sign-ins allowed per client per window (seconds)
TRUST_FORWARDED = os.environ.get('MOBILE_TMUX_TRUST_FORWARDED') == '1'  # off by default: a proxy that passes the client's own header through would let anyone dodge the limit
_failures = {}
_token = [None, '']  # [file identity, token]; never holds an empty token
_token_lock = threading.Lock()  # not _lock: attempt() holds that one while it calls token()
_lock = threading.Lock()
HOOK_WINDOW = 30
HOOK_CHALLENGE = re.compile(r'[a-zA-Z0-9_-]{32}')
# 32 held hooks at two polls per second use about 3,840 entries across the window and clock skew.
MAX_HOOK_CHALLENGES = 8192
_hook_challenges = OrderedDict()
_hook_lock = threading.Lock()


def is_loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == 'localhost'


def _tailscale_extra_uids():
    value = os.environ.get('MOBILE_TMUX_TAILSCALE_UIDS', '')
    if not value:
        return set()
    parts = [part.strip() for part in value.split(',')]
    if any(re.fullmatch(r'[0-9]+', part) is None for part in parts):
        raise ValueError('Expected comma-separated non-negative UIDs.')
    return {int(part) for part in parts}


def check_startup(host):
    """Refuse a setup that would leave the server open."""
    if MODE not in ('token', 'proxy'):
        raise SystemExit('MOBILE_TMUX_AUTH must be "token" or "proxy".')
    if MODE == 'proxy' and not is_loopback(host):
        raise SystemExit('MOBILE_TMUX_AUTH=proxy trusts whatever reaches the server, so MOBILE_TMUX_HOST must be a loopback address.')
    try:
        _tailscale_extra_uids()
    except ValueError:
        raise SystemExit('MOBILE_TMUX_TAILSCALE_UIDS must contain comma-separated non-negative integers.') from None


class TokenFileError(RuntimeError):
    """The token file exists but gives no token. Tether never replaces it: a new token signs out every device."""


def _read_token():
    """The stored token. FileNotFoundError when there is no token file. Call with _token_lock held."""
    try:
        info = TOKEN_FILE.stat()
        stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        if _token[0] != stamp:  # re-read only when the file changed
            value = TOKEN_FILE.read_text(encoding='utf-8').strip()
            if not value:
                _token[:] = [None, '']
                raise TokenFileError(f'{TOKEN_FILE}: the token file is empty. Remove it to get a new token.')
            _token[:] = [stamp, value]
        return _token[1]
    except FileNotFoundError:
        _token[:] = [None, '']
        if TOKEN_FILE.is_symlink():  # the file is elsewhere, for example on a volume that is not mounted
            raise TokenFileError(f'{TOKEN_FILE}: the link has no target. Tether does not replace it.') from None
        raise
    except (OSError, UnicodeError) as exc:
        _token[:] = [None, '']
        raise TokenFileError(f'{TOKEN_FILE}: Tether cannot read the token file and does not replace it.') from exc


def _create_token():
    value = secrets.token_urlsafe(24)
    descriptor, temporary = tempfile.mkstemp(dir=TOKEN_FILE.parent, prefix='.token.', suffix='.tmp')  # owner-only
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            stream.write(value + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, TOKEN_FILE)  # publishes the whole file, and never over another token
        except FileExistsError:
            return _read_token()
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK):
                raise
            try:  # no hard links on this file system
                return _read_token()
            except FileNotFoundError:
                os.replace(temporary, TOKEN_FILE)
        return value
    finally:
        Path(temporary).unlink(missing_ok=True)


def token():
    """The access token; created (owner-only file) only when there is no token file."""
    with _token_lock:  # also guards creation where file_lock cannot (no fcntl)
        try:
            return _read_token()
        except FileNotFoundError:
            pass
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with file_lock.exclusive(TOKEN_FILE.with_name(TOKEN_FILE.name + '.lock'), legacy=False):
            try:
                return _read_token()
            except FileNotFoundError:
                pass
            return _create_token()


MAC_TAILSCALE_CLIS = ('/usr/local/bin/tailscale', '/Applications/Tailscale.app/Contents/MacOS/Tailscale')


def _tailscale_cli():
    """`tailscale` on PATH; on macOS also the Standalone launcher and the App Store app's bundled CLI.

    A launchd service PATH often lacks /usr/local/bin, and the App Store app installs no launcher at all.
    """
    if sys.platform == 'darwin' and shutil.which('tailscale') is None:
        for path in MAC_TAILSCALE_CLIS:
            if os.access(path, os.X_OK):
                return path
    return 'tailscale'


def _tailscale_status():
    """Share parsed status and normalized own IPs for 300 seconds after a successful lookup."""
    global _tailscale_status_cache
    with _tailscale_status_lock:
        if _tailscale_status_cache is not None:
            expires, result = _tailscale_status_cache
            if time.monotonic() < expires:
                return result
        # The macOS app binary picks GUI or CLI mode from terminal variables that a LaunchAgent lacks; force CLI.
        extra = {'env': {**os.environ, 'TAILSCALE_BE_CLI': '1'}} if sys.platform == 'darwin' else {}
        try:
            command = subprocess.run([_tailscale_cli(), 'status', '--json'], capture_output=True, text=True,
                                     timeout=5, check=True, **extra)
            status = json.loads(command.stdout)
            addresses = status['Self']['TailscaleIPs']
            if not isinstance(addresses, list) or not addresses or not all(isinstance(ip, str) for ip in addresses):
                return None, frozenset()
            # Compare address bytes so an IPv6 scope does not change the address's identity.
            own_ips = frozenset(procinfo.unmapped_ip(ipaddress.ip_address(ip)).packed for ip in addresses)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return None, frozenset()  # try again on the next request
        result = status, own_ips
        _tailscale_status_cache = time.monotonic() + 300, result
        return result


def tailscale_users():
    """Tailscale logins that may sign in without the token: the tailscale-users file, else the login that owns this machine."""
    try:
        return {line.strip().lower() for line in TAILSCALE_USERS_FILE.read_text().splitlines() if line.strip() and not line.startswith('#')}
    except OSError:
        pass
    status, _ = _tailscale_status()
    try:
        owner = status['User'][str(status['Self']['UserID'])]['LoginName']
    except (KeyError, TypeError):
        return set()
    return {owner.lower()} if isinstance(owner, str) else set()


def tailscale_signed_in(handler):
    """Require an allowed login, a trusted loopback socket UID and a single remote IP in X-Forwarded-For.

    Serve sets X-Forwarded-For to this machine's Tailscale IP for requests that start here. Those requests need
    the token. Linux trusts root, Tether's UID and configured UIDs. macOS requires proof of Tether's UID.
    A proxy, tunnel or port forward under a trusted UID can pass client headers to loopback with the same trust.
    This includes ngrok, cloudflared or an ssh -L forward under such a UID. Set MOBILE_TMUX_TAILSCALE=0 in that setup.
    """
    try:
        if MODE != 'token' or not TAILSCALE:
            return False
        login = handler.headers.get('Tailscale-User-Login')
        if not login or login.strip().lower() not in tailscale_users():
            return False
        if not procinfo.unmapped_ip(ipaddress.ip_address(handler.client_address[0])).is_loopback:
            return False
        forwarded = [value for name, value in handler.headers.items() if name.lower() == 'x-forwarded-for']
        if len(forwarded) != 1 or ',' in forwarded[0]:
            return False
        client_ip = procinfo.unmapped_ip(ipaddress.ip_address(forwarded[0].strip()))
        if client_ip.is_loopback:
            return False
        if not hasattr(handler, '_tailscale_peer_uid'):
            handler._tailscale_peer_uid = None  # Cache lookup failures as well as verified UIDs.
            connection = handler.connection
            handler._tailscale_peer_uid = procinfo.tcp_peer_uid(connection.getpeername(), connection.getsockname())
        if handler._tailscale_peer_uid not in {0, os.getuid(), *_tailscale_extra_uids()}:
            return False
        _, own_ips = _tailscale_status()
        return bool(own_ips) and client_ip.packed not in own_ips
    except Exception:
        return False  # Failure to verify the header leaves the token sign-in available.


def session_value(secret=None):
    return hmac.new((secret or token()).encode(), b'mobile-tmux-session', hashlib.sha256).hexdigest()


def hook_keys(secret):
    return tuple(hmac.digest(secret.encode(), purpose, 'sha256')
                 for purpose in (b'tether-hook-request', b'tether-hook-reply'))


def mac_matches(actual, expected):
    return (isinstance(actual, str) and re.fullmatch(r'[0-9a-f]{64}', actual) is not None
            and hmac.compare_digest(actual, expected))


def authenticate_hook(peer, mac, stream, length, limit):
    """Authenticate the exact request bytes before using the JSON."""
    if not is_loopback(peer) or not isinstance(mac, str) or not re.fullmatch(r'[0-9a-f]{64}', mac):
        return None
    try:
        size = int(length)
        if not 0 < size <= limit:
            return None
        secret = TOKEN_FILE.read_text().strip()
        if not secret:
            return None
        request_key, reply_key = hook_keys(secret)
        raw = stream.read(size)
        if len(raw) != size or not mac_matches(mac, hmac.digest(request_key, raw, 'sha256').hex()):
            return None
        body = json.loads(raw)
        if not isinstance(body, dict):
            return None
        stamp, challenge = body.get('ts'), body.get('challenge')
        if (type(stamp) not in (int, float) or not math.isfinite(stamp)
                or not isinstance(challenge, str) or not HOOK_CHALLENGE.fullmatch(challenge)):
            return None
        with _hook_lock:
            now = time.monotonic()
            if abs(time.time() - stamp) > HOOK_WINDOW:
                return None
            while _hook_challenges and next(iter(_hook_challenges.values())) < now:
                _hook_challenges.popitem(last=False)
            if challenge in _hook_challenges or len(_hook_challenges) >= MAX_HOOK_CHALLENGES:
                return None
            _hook_challenges[challenge] = now + 2 * HOOK_WINDOW
        return body, reply_key
    except (OSError, TypeError, ValueError, OverflowError, RecursionError):
        pass
    return None


def cookie_header(secure):
    return '%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Strict%s' % (COOKIE, session_value(), MAX_AGE, '; Secure' if secure else '')


def signed_in(cookie_text):
    """True when the Cookie header carries a valid session (always true in proxy mode)."""
    if MODE == 'proxy':
        return True
    for part in (cookie_text or '').split(';'):
        name, _, value = part.strip().partition('=')
        if name == COOKIE and hmac.compare_digest(value.encode(), session_value().encode()):
            return True
    return False


def client_id(peer, forwarded):
    """Who is signing in. Behind a local proxy every request comes from loopback, so with MOBILE_TMUX_TRUST_FORWARDED=1 the
    address the proxy put last in X-Forwarded-For stands for the person; otherwise (or from anywhere else) it is the peer."""
    last = (forwarded or '').split(',')[-1].strip()
    return last[:64] if TRUST_FORWARDED and last and is_loopback(peer) else peer


def attempt(client, candidate):
    """Check a submitted token; 'ok', 'wrong' or 'blocked' (too many recent failures from this client)."""
    now = time.time()
    with _lock:
        recent = [moment for moment in _failures.get(client, []) if now - moment < WINDOW]
        if len(recent) >= LIMIT:
            _failures[client] = recent
            return 'blocked'
        if isinstance(candidate, str) and hmac.compare_digest(candidate.strip().encode(), token().encode()):
            _failures.pop(client, None)
            return 'ok'
        _failures[client] = recent + [now]
    return 'wrong'


HOST_HEADER = re.compile(r'(?:\[([0-9a-f:.]+)\]|([a-z0-9.-]+))(?::[0-9]{1,5})?')
HOST_RETRY = 30  # seconds before another `tailscale status` lookup for a Host name after a failure
_serve_name_retry = [0.0]
_serve_name_lock = threading.Lock()


def configured_hosts():
    """MOBILE_TMUX_ALLOWED_HOSTS: comma-separated exact host names, such as a reverse proxy's own domain."""
    names = {name.strip().lower().removesuffix('.') for name in os.environ.get('MOBILE_TMUX_ALLOWED_HOSTS', '').split(',')}
    names.add(os.environ.get('MOBILE_TMUX_HOST', '').strip().lower().removesuffix('.'))
    names.discard('')
    return names


def _serve_name():
    """This machine's Tailscale name, which Serve forwards as Host; None when unknown.

    The lock holds the retry deadline and the lookup together, so concurrent requests during an outage start one
    `tailscale status`, not one each.
    """
    with _serve_name_lock:
        if time.monotonic() < _serve_name_retry[0]:
            return None
        status, _ = _tailscale_status()
        try:
            name = status['Self']['DNSName'].lower().removesuffix('.')
        except (KeyError, TypeError, AttributeError):
            name = ''
        if not name:
            _serve_name_retry[0] = time.monotonic() + HOST_RETRY
            return None
        return name


def host_status(values):
    """DNS rebinding guard: None when the request has one Host header that names this server, else 400 or 403.

    A web page can point a DNS name it controls at 127.0.0.1. The browser then sends that name as Host, and the
    Origin check passes because Origin and Host agree. So Tether answers only names that a page cannot point here:
    localhost, an IP address, this machine's Tailscale name, the bind address and MOBILE_TMUX_ALLOWED_HOSTS.
    Any port passes: Tailscale Serve and proxies forward from other ports than Tether's own.
    A missing, repeated or malformed Host gets 400 (RFC 9112 section 3.2); a well-formed unknown name gets 403.
    """
    if len(values) != 1:
        return 400
    match = HOST_HEADER.fullmatch(values[0].strip().lower())
    if match is None:
        return 400
    literal, name = match.groups()
    if literal is not None:
        try:
            return None if ipaddress.ip_address(literal).version == 6 else 400
        except ValueError:
            return 400
    name = name.removesuffix('.')
    if not name:
        return 400
    try:
        ipaddress.IPv4Address(name)
        return None
    except ValueError:
        pass
    return None if name == 'localhost' or name in configured_hosts() or name == _serve_name() else 403


def same_origin(origin, host):
    """The Origin header must name this very host (http or https); a different site cannot post here."""
    from urllib.parse import urlsplit
    parts = urlsplit(origin or '')
    return parts.scheme in ('http', 'https') and parts.netloc == host


LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tether</title><style>
:root{color-scheme:dark light;--focus:#58a6ff}body{margin:0;min-height:100dvh;display:grid;place-items:center;background:#0d1117;color:#e6edf3;font:16px system-ui,sans-serif}
form{width:min(340px,86vw);display:grid;gap:12px}h1{font-size:1.2rem;margin:0}label{display:grid;gap:6px}
input,button{font:inherit;padding:12px;border-radius:8px;border:1px solid #30363d}
input{min-width:0;background:#161b22;color:inherit}button{background:#0969da;color:#fff;border:0}p{margin:0;color:#f85149;min-height:1.2em;font-size:.9rem}
:focus-visible{outline:2px solid var(--focus);outline-offset:2px}
@media(prefers-color-scheme:light){:root{--focus:#0969da}body{background:#fff;color:#1f2328}input{background:#f6f8fa}p{color:#cf222e}}
</style></head><body><main><form method="post" action="/mobile/login"><h1>Tether</h1>
<label for="access-token">Access token<input id="access-token" name="token" type="password" autocomplete="current-password" aria-describedby="login-error" autofocus required></label>
<button>Sign in</button><p id="login-error">__ERROR__</p></form></main>
<script>var t=location.hash.slice(1);if(t){history.replaceState(null,'',location.pathname);document.querySelector('input').value=decodeURIComponent(t);document.querySelector('form').submit()}</script>
</body></html>"""

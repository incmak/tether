#!/usr/bin/env python3
"""Stdlib Playwright MCP launcher for Tether-started Antigravity tabs (B1439).

Resolves and proves Tether's live shared-browser CDP proxy at MCP start (never trusting
stale/missing shell env and never writing tokens to argv, launch files, or logs), injects
PLAYWRIGHT_MCP_CDP_ENDPOINT (with ?token= query auth so Playwright strips it from errors)
into the child environment only, and execs the pinned `npx -y @playwright/mcp`. Refuses non-zero
when Tether's browser is off or unproven so Playwright never launches a standalone browser.
"""
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
from urllib.error import HTTPError

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import agent_browser_cli

PLAYWRIGHT_COMMAND = 'npx'
CDP_TIMEOUT_MS = 45000
NAVIGATION_TIMEOUT_MS = 30000
ACTION_TIMEOUT_MS = 5000
# Pinned: agy_hooks.BROWSER_MCP_ALLOW_TOOLS lets these tools run without a question, so a new release must not add a
# file or code argument to one of them unseen. To upgrade, save its tools/list in the fixture that
# test_agy_browser_mcp.py names, read the differences, then change this version.
PLAYWRIGHT_VERSION = '0.0.87'
PLAYWRIGHT_ARGS = (
    '-y',
    f'@playwright/mcp@{PLAYWRIGHT_VERSION}',
    '--cdp-timeout', str(CDP_TIMEOUT_MS),
    '--timeout-navigation', str(NAVIGATION_TIMEOUT_MS),
    '--timeout-action', str(ACTION_TIMEOUT_MS),
)
ENV_PREFIX = 'PLAYWRIGHT_MCP_'
ENV_VAR = 'PLAYWRIGHT_MCP_CDP_ENDPOINT'
_TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{43}$')
_OPEN_RO = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
_MAX_CONFIG_BYTES = 65536


def _read_config(path):
    fd = os.open(path, _OPEN_RO)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > _MAX_CONFIG_BYTES:
            raise ValueError('Invalid shared browser config file.')
        with os.fdopen(fd, 'rb') as stream:
            fd = -1
            raw = stream.read(_MAX_CONFIG_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_CONFIG_BYTES:
        raise ValueError('Shared browser config file is too large.')
    data = json.loads(raw.decode('utf-8'))
    if not isinstance(data, dict):
        raise ValueError('Invalid shared browser config.')
    return data


def _redact(text, token, url):
    cleaned = str(text)
    if url:
        cleaned = cleaned.replace(url, '[redacted]')
    if token:
        cleaned = cleaned.replace(token, '[redacted]')
    return ' '.join(cleaned.split())[:200]


def _candidate_ports(config):
    ports = []
    for key in ('live_port', 'port'):
        value = config.get(key)
        if type(value) is int and 0 < value < 65536 and value not in ports:
            ports.append(value)
    return ports


def resolve_live_endpoint(config_path):
    """Read Tether's agent-browser.json, prove the live listener, check /health, and return (cdp_endpoint, error)."""
    try:
        config = _read_config(config_path)
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None, 'Tether shared browser config is unavailable; refusing to start Playwright.'
    if config.get('enabled') is not True:
        return None, 'Tether shared browser is disabled.'
    token = config.get('token')
    if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
        return None, 'Tether shared browser config is invalid.'
    ports = _candidate_ports(config)
    if not ports:
        return None, 'Tether shared browser config has no valid port.'

    for port in ports:
        candidate = f'ws://127.0.0.1:{port}/cdp/{token}'
        conn = agent_browser_cli.proven(candidate)
        if conn is None:
            continue
        try:
            try:
                response = agent_browser_cli.call(conn, candidate, 'health', timeout=5)
            except HTTPError as exc:
                if exc.code != 503:
                    return None, f'Tether shared browser health check failed (HTTP {exc.code}).'
                response = exc
            with response:
                result = json.load(response)
            if isinstance(result, dict) and result.get('ok') is True:
                return f'ws://127.0.0.1:{port}/cdp?token={token}', ''
            reason = result.get('reason') if isinstance(result, dict) else 'unavailable'
            return None, 'Tether shared browser is off: ' + _redact(reason or 'unavailable', token, candidate)
        except (OSError, HTTPException, ValueError, UnicodeError, RecursionError):
            return None, 'Tether shared browser health check failed.'
        finally:
            try:
                conn.close()
            except OSError:
                pass
    return None, 'Tether shared browser did not prove itself; refusing to start Playwright.'


def _parse_args(args):
    if len(args) == 2 and args[0] == '--config' and isinstance(args[1], str) and args[1]:
        raw = args[1]
        if not os.path.isabs(raw) or '\x00' in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
            raise ValueError('Invalid --config path.')
        return Path(raw)
    raise ValueError('Usage: agy_browser_mcp.py --config ABS_PATH')


def launch(args=None, *, env=None, stderr=None, which=None, exec_fn=os.execve):
    argv = list(sys.argv[1:] if args is None else args)
    run_env = os.environ if env is None else env
    err = sys.stderr if stderr is None else stderr
    try:
        config_path = _parse_args(argv)
    except ValueError as exc:
        print(str(exc), file=err)
        return 1
    endpoint, error = resolve_live_endpoint(config_path)
    if not endpoint:
        print(error, file=err)
        return 1
    if which is None:
        npx = shutil.which(PLAYWRIGHT_COMMAND, path=run_env.get('PATH'))
    else:
        npx = which(PLAYWRIGHT_COMMAND)
    if not npx:
        print('Tether shared browser error: npx is not on PATH.', file=err)
        return 1
    child_env = {key: value for key, value in run_env.items() if not key.startswith(ENV_PREFIX)}
    child_env[ENV_VAR] = endpoint
    try:
        exec_fn(npx, [PLAYWRIGHT_COMMAND, *PLAYWRIGHT_ARGS], child_env)
    except OSError as exc:
        print(f'Tether shared browser error: could not start Playwright ({exc.strerror or type(exc).__name__}).', file=err)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(launch())

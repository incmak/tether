#!/usr/bin/env python3
"""Check that the running Tether can place urgent calls (B1143). Run it on the Tether host after a deploy.

  python3 scripts/check_calls.py

It reads GET /mobile/api/urgent-calls with the local hook credential and prints each setup step.
Exit codes: 0 BriskBot is connected and the call speech worker answers; 1 a step is missing; 2 not checked.
It never prints the token.
"""
import json
from pathlib import Path
import sys
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
import agent_tab_cli  # noqa: E402  (server/agent_tab_cli.py: the local credential and port)

PATH = '/mobile/api/urgent-calls'


def main():
    try:
        opener, request = agent_tab_cli.connection({}, PATH)
        request.data, request.method = None, 'GET'
        with opener.open(request, timeout=15) as response:
            state = json.loads(response.read(262144))
    except HTTPError as exc:
        print(f'not checked: HTTP {exc.code}: {agent_tab_cli.http_error(exc)}')
        return 2
    except (URLError, OSError, ValueError) as exc:
        print(f'not checked: {type(exc).__name__}: {exc}')
        return 2
    setup = state.get('setup') or {}
    bot, worker = setup.get('briskbot') or {}, setup.get('worker') or {}
    print(f"briskbot: address {bot.get('address')}, token {bot.get('token')}, source {bot.get('source')}")
    print(f"worker: {worker.get('state')} ({worker.get('owner') or 'no unit'})")
    print(f"available: {state.get('available')}, ready: {state.get('ready')}")
    if 'ready' not in state:
        print('not checked: this server is older than B1143')
        return 2
    return 0 if state.get('available') is True and state.get('ready') is True else 1


if __name__ == '__main__':
    sys.exit(main())

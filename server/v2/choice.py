"""Which UI opens at /chat/, and the switch page /mobile/ui. A plain form: it works when no JavaScript runs."""
import json
import logging
import os
import secrets
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from v2.codec import parse
from v2.v1 import CONFIG, Handler, agent_refused, same_origin

log = logging.getLogger(__name__)
FILE = CONFIG / 'ui-choice.json'
Ui = Literal['v1', 'v2']
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Tether version</title><style>
:root{color-scheme:light dark}body{margin:0;background:#f7f5f0;color:#29261b;font:16px/1.5 system-ui,sans-serif}
main{max-width:32rem;margin:auto;padding:2rem 1rem}h1{font-size:1.25rem}form{display:grid;gap:.75rem}
button{font:inherit;min-height:44px;padding:.6rem 1rem;border:1px solid #8a877c;border-radius:8px;background:none;color:inherit;text-align:left}
button[disabled]{opacity:.6}:focus-visible{outline:2px solid #c96442;outline-offset:2px}
@media(prefers-color-scheme:dark){body{background:#262624;color:#eeece2}}</style></head><body><main>
<h1>Tether version</h1><p>%s</p><form method="post" action="/mobile/ui">
<button name="ui" value="v1"%s>%s</button><button name="ui" value="v2"%s>%s</button></form>
<p>Your tabs, chats and sign-in are the same in both. You can switch back here at any time.</p></main></body></html>"""


def chosen() -> Ui:
    """A missing or broken file, or one from a later version, means v1."""
    try:
        saved = parse(FILE.read_bytes())
        return 'v2' if (saved.number('schema'), saved.text('ui')) == (1, 'v2') else 'v1'
    except FileNotFoundError:
        return 'v1'
    except (OSError, ValueError) as why:
        log.warning('%s is not readable, so Tether opens v1: %s', FILE.name, why)
        return 'v1'


def opens_v2(path: str, healthy: bool) -> bool:
    """Links that only v1 can open (go=, shared=) and ?ui=v1 always open v1."""
    asked = parse_qs(urlsplit(path).query, keep_blank_values=True)
    return healthy and asked.get('ui') != ['v1'] and not asked.keys() & {'go', 'shared'} and chosen() == 'v2'


def page(web: Handler, problem: str) -> None:
    now = chosen()
    line = f'You use {now} now.' + (f' v2 is not ready: {problem} Tether opens v1 until it is.' if problem else '')
    here = ' disabled'
    web.respond(200, PAGE % (line, here if now == 'v1' else '', 'Tether v1 (in use)' if now == 'v1' else 'Use Tether v1',
                             here if now == 'v2' else '', 'Tether v2 (in use)' if now == 'v2' else 'Use Tether v2'), 'text/html')


def choose(web: Handler) -> None:
    """A form cannot send X-Codex-Mobile, so an Origin that matches is required here."""
    web.close_connection = True
    if agent_refused(web, '/mobile/ui'):
        return
    if not same_origin(web):
        web.respond(403, 'Reload the page and try again.', 'text/plain')
        return
    size = web.headers.get('Content-Length', '')
    body = web.rfile.read(5) if size == '5' else b''
    if body not in (b'ui=v1', b'ui=v2'):
        web.respond(400, 'Choose v1 or v2.', 'text/plain')
        return
    ui = body.decode()[3:]
    FILE.parent.mkdir(parents=True, exist_ok=True)
    fresh = FILE.with_name(f'{FILE.name}.{secrets.token_hex(4)}')
    fresh.write_text(json.dumps({'schema': 1, 'ui': ui}))
    os.replace(fresh, FILE)
    web.send_response(303)
    web.send_header('Location', '/chat/v2/' if ui == 'v2' else '/chat/?ui=v1')
    web.send_header('Cache-Control', 'no-store')
    web.send_header('Content-Length', '0')
    web.end_headers()

"""Where v2 meets server.py: routes, the event stream, the page files and the background loops."""
import hashlib
import json
import logging
import mimetypes
import threading
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from v2 import choice, controls
from v2.accounts import Accounts
from v2.chats import Chats, Miss
from v2.codec import Obj, parse, to_json
from v2.store import Row, Store
from v2.tabs import Tabs
from v2.types import Agent, Change, Json, Refused, SetModel, SetUltracode, Settled, Unconfirmed
from v2.v1 import FAULTS, UI, V1, Handler, agent_refused, same_origin
from v2.v1 import Ports as Ports

log = logging.getLogger(__name__)
SHAPE = hashlib.sha256((Path(__file__).parent / 'types.py').read_bytes()).hexdigest()[:12]
API = '/mobile/api/v2/'
AGENTS: tuple[Agent, ...] = ('claude', 'codex', 'antigravity')
LEFT = (BrokenPipeError, ConnectionResetError, TimeoutError)     # the page closed the connection
STREAM, BEAT, WARM, QUIET = 600.0, 15.0, 300.0, 10.0
GZIP_SITES = (None, 'same-origin', 'none')                     # as in v1: another site must not measure packed sizes


class Bad(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code = status, code


@dataclass
class Running:
    """Everything that lives from start() to stop()."""
    v1: V1
    store: Store
    chats: Chats
    tabs: Tabs
    accounts: Accounts
    stopping: threading.Event = field(default_factory=threading.Event)
    seen: float = 0.0                                            # when a stream was last open
    began: dict[str, float] = field(default_factory=dict)        # loop name -> when it first did work
    passes: dict[str, float] = field(default_factory=dict)       # loop name -> when its last pass ended

    def wanted(self) -> bool:
        return time.monotonic() - self.seen < WARM or choice.chosen() == 'v2'

    def loop(self, name: str, every: float, step: Callable[[], None]) -> None:
        said, last = '', -QUIET
        while not self.stopping.wait(every):
            now = time.monotonic()
            if not self.wanted():                                   # old times would call the next start a fault
                self.began.pop(name, None)
                self.passes.pop(name, None)
                continue
            if now - self.seen > 3 and now - last < QUIET:          # slow while no page is open
                continue
            last = now
            self.began.setdefault(name, now)
            try:
                step()
                self.passes[name] = time.monotonic()
                said = ''
            except Exception as problem:                         # any other error would end this loop for good
                if said != (said := repr(problem)):
                    log.exception('v2 loop %s failed', name)


_live: list[Running] = []                                        # empty until start()


def start(ports: Ports) -> None:
    v1, store = V1(ports), Store()
    chats, accounts = Chats(v1, store), Accounts(v1, store)
    run = Running(v1, store, chats, Tabs(v1, store, chats, accounts), accounts)
    run.seen = -WARM
    steps: list[tuple[str, float, Callable[[], None]]] = [('tabs', 1.0, run.tabs.step), ('chats', 0.25, chats.step)]
    steps += [(f'accounts-{agent}', 1.0, lambda agent=agent: accounts.step(agent)) for agent in AGENTS]
    for name, every, step in steps:
        threading.Thread(target=run.loop, args=(name, every, step), name=f'v2-{name}', daemon=True).start()
    _live[:] = [run]


def stop() -> None:
    for run in _live:
        run.stopping.set()


def problem() -> str:
    """Why /chat/ must not open v2 now, or ''."""
    if not _live:
        return 'It did not start.'
    if not (UI / 'index.html').is_file():
        return 'Its page is not built.'
    for loop in ('tabs', 'chats'):
        last = _live[0].passes.get(loop, _live[0].began.get(loop))
        if last is not None and _live[0].wanted() and time.monotonic() - last > 120:
            return f'It has not read the {loop} for 2 minutes.'
    return ''


def handles(path: str) -> bool:
    return path in ('/mobile/ui', '/mobile/api/v2/controls', '/mobile/api/v2/check')


def get(web: Handler, path: str) -> bool:
    """False = v1 serves it."""
    try:
        if path in ('/chat/', '/chat/v2') or path.startswith('/chat/v2/'):
            return _page(web, path)
        if path != '/mobile/ui' and not path.startswith(API):
            return False
        if not web.deny():
            _get(web, path)
    except LEFT:
        web.close_connection = True
    except (Bad, Miss) as why:
        _fail(web, why.status, why.code, str(why))
    except Exception:
        log.exception('v2 GET %s failed', path)
        if path == '/chat/':
            return False
        _fail(web, 503, 'v2-fault', 'Tether v2 could not answer. The server log has the reason.')
    return True


def _page(web: Handler, path: str) -> bool:
    """The pages are public, like v1's: the data behind them needs the cookie."""
    if path != '/chat/':
        if path == '/chat/v2':
            _go(web, '/chat/v2/')
        else:
            _file(web, unquote(path.removeprefix('/chat/v2/')))
        return True
    if not choice.opens_v2(web.path, not problem()):
        return False
    query = urlsplit(web.path).query
    _go(web, '/chat/v2/' + (f'?{query}' if query else ''))
    return True


def _go(web: Handler, where: str) -> None:
    web.send_response(302)
    web.send_header('Location', where)
    web.send_header('Cache-Control', 'no-store')
    web.send_header('Content-Length', '0')
    web.end_headers()


def _get(web: Handler, path: str) -> None:
    if path == '/mobile/ui':
        choice.page(web, problem())
        return
    if not _live:
        raise Bad(503, 'v2-fault', 'Tether v2 did not start.')
    run, asked = _live[0], {key: values[0] for key, values in parse_qs(urlsplit(web.path).query).items()}
    chat = asked.get('chat', '')
    match path.removeprefix(API):
        case 'events':
            _events(web, run, asked, chat)
        case 'older':
            items, first = run.chats.older(chat, _number(asked, 'before'))
            _answer(web, 200, {'items': to_json(items), 'start': first})
        case 'tool':
            found = run.chats.detail(chat, asked.get('id', ''), _number(asked, 'call'), _number(asked, 'result'))
            _answer(web, 200, to_json(found))
        case 'health':
            now = time.monotonic()
            _answer(web, 200, {'shape': SHAPE, 'epoch': run.store.epoch, 'built': (UI / 'index.html').is_file(),
                               'loops': {name: round(now - at, 1) for name, at in run.passes.copy().items()}})
        case _:
            raise Bad(404, 'not-found', 'Tether has no such page.')


def _number(asked: dict[str, str], key: str) -> int:
    text = asked.get(key, '0') or '0'
    if not text.removeprefix('-').isdecimal():
        raise Bad(400, 'bad-request', f'{key} must be a number.')
    return int(text)


def _file(web: Handler, name: str) -> None:
    root = UI.resolve()
    target = (root / name).resolve()
    if target != root and root not in target.parents:
        raise Bad(404, 'not-found', 'Tether has no such page.')
    if root / 'assets' in target.parents:
        if not target.is_file():
            raise Bad(404, 'not-found', 'This page is from an older build. Reload it.')
        packed = target.with_name(target.name + '.br')
        small = packed.is_file() and 'br' in web.headers.get('Accept-Encoding', '').replace(',', ' ').split()
        kind = 'text/javascript' if target.suffix == '.js' else mimetypes.guess_type(target.name)[0]
        web.respond(200, (packed if small else target).read_bytes(), kind or 'application/octet-stream',
                    'max-age=31536000, immutable',
                    {'Vary': 'Accept-Encoding'} | ({'Content-Encoding': 'br'} if small else {}))
    elif (root / 'index.html').is_file():
        web.respond(200, (root / 'index.html').read_bytes(), 'text/html', 'no-cache')
    else:
        _go(web, '/chat/?ui=v1')


def _frame(row: Row) -> dict[str, Json]:
    sort, _, name = row.key.partition('/')
    value = None if row.value is None else to_json(row.value)
    if sort == 'item':
        return {'kind': 'item', 'chat': name.partition('#')[0], 'seq': row.seq, 'value': value}
    return {'kind': sort, 'id': name, 'seq': row.seq, 'value': value}


def _events(web: Handler, run: Running, asked: dict[str, str], chat: str) -> None:
    known = asked.get('epoch') == run.store.epoch
    seq, chat_seq = (_number(asked, 'seq'), _number(asked, 'chat_seq')) if known else (0, 0)
    small = 'gzip' in web.headers.get('Accept-Encoding', '') and web.headers.get('Sec-Fetch-Site') in GZIP_SITES
    pack = zlib.compressobj(6, zlib.DEFLATED, 31) if small else None
    web.send_response(200)
    for name, value in (('Content-Type', 'text/event-stream; charset=utf-8'), ('Cache-Control', 'no-store'),
                        ('X-Accel-Buffering', 'no'), ('Vary', 'Accept-Encoding, Sec-Fetch-Site'),
                        ('X-Content-Type-Options', 'nosniff'), ('Connection', 'close'),
                        *([('Content-Encoding', 'gzip')] if pack else [])):
        web.send_header(name, value)
    web.end_headers()
    web.close_connection = True

    def send(frames: list[dict[str, Json]]) -> None:
        data = ''.join(f'data: {json.dumps(frame)}\n\n' for frame in frames).encode()
        web.wfile.write(pack.compress(data) + pack.flush(zlib.Z_SYNC_FLUSH) if pack else data)
        web.wfile.flush()
    try:
        run.seen = time.monotonic()
        send([{'kind': 'hello', 'epoch': run.store.epoch, 'shape': SHAPE, 'reset': seq == 0}])
        until = time.monotonic() + 10
        while 'tabs' not in run.passes and time.monotonic() < until and not run.stopping.wait(0.1):
            run.seen = time.monotonic()
        with run.v1.watching(chat.partition('/')[0]), run.chats.showing(chat):
            _stream(run, chat, seq, chat_seq, send)
    except LEFT:
        return                                                   # the page left: nobody to tell
    except FAULTS:
        log.exception('v2 stream failed')                        # the page sees a closed stream and asks again


def _stream(run: Running, chat: str, seq: int, chat_seq: int, send: Callable[[list[dict[str, Json]]], None]) -> None:
    began, beat, first = time.monotonic(), -BEAT, seq == 0
    while time.monotonic() - began < STREAM and not run.stopping.is_set():
        run.seen = now = time.monotonic()
        rows, upto = run.store.after(seq, chat, chat_seq)
        frames = [_frame(row) for row in rows if not (first and row.value is None)]
        if now - beat >= BEAT or first:
            frames.append({'kind': 'ready', 'seq': upto})
            beat = now
        if frames:
            send(frames)
        seq = chat_seq = upto
        first = False
        run.store.wait(seq, 1.0)


def post(web: Handler) -> None:
    path = web.path
    if web.deny():
        return
    try:
        if path == '/mobile/ui':
            choice.choose(web)
            return
        if not same_origin(web) or web.headers.get('X-Codex-Mobile') != '1':
            raise Bad(403, 'reload', 'Reload the page and try again.')
        if agent_refused(web, path):
            web.close_connection = True
            return
        if not _live:
            raise Bad(503, 'v2-fault', 'Tether v2 did not start.')
        if path == '/mobile/api/v2/check':
            _check(web, _live[0])
        else:
            _controls(web, _live[0])
    except LEFT:
        web.close_connection = True
    except Bad as why:
        web.close_connection = True
        _fail(web, why.status, why.code, str(why))
    except Exception:
        log.exception('v2 POST %s failed', path)
        _fail(web, 503, 'v2-fault', 'Tether v2 could not do this. The server log has the reason.')


def _body(web: Handler, keys: frozenset[str], more: frozenset[str] = frozenset()) -> Obj:
    size = web.headers.get('Content-Length', '')
    if not size.isdecimal() or int(size) > 16384:
        raise Bad(413, 'too-large', 'That request is too large.')
    try:
        body = parse(web.rfile.read(int(size)))
    except ValueError as why:
        raise Bad(400, 'bad-request', 'The request is not JSON.') from why
    if not keys <= frozenset(body.keys()) <= keys | more:
        raise Bad(400, 'bad-request', 'The request has the wrong fields. Reload the page.')
    return body


def _check(web: Handler, run: Running) -> None:
    asked = _body(web, frozenset({'agent'})).text('agent')
    for agent in AGENTS:
        if agent == asked:
            run.accounts.check(agent, 10.0)
            _answer(web, 202, None)
            return
    raise Bad(400, 'bad-request', 'Tether does not know this agent.')


def _change(asked: Obj) -> Change:
    match asked.text('kind'), frozenset(asked.keys()):
        case 'ultracode', keys if keys == {'kind', 'on'} and isinstance(asked.raw['on'], bool):
            return SetUltracode(asked.flag('on'))
        case 'model', keys if keys == {'kind', 'model', 'effort'} and asked.text('model'):
            return SetModel(asked.text('model'), asked.text('effort'))
        case _:
            raise Bad(400, 'bad-request', 'Tether does not know this change. Reload the page.')


def _controls(web: Handler, run: Running) -> None:
    body = _body(web, frozenset({'session', 'thread', 'change'}), frozenset({'holdEpoch'}))
    if not body.text('session'):
        raise Bad(400, 'bad-request', 'The request names no tab.')
    got = controls.change(run.v1, run.store, body.text('session'), body.text('thread'), body.text('holdEpoch'),
                          _change(body.obj('change')))
    match got:
        case Settled():
            _answer(web, 200, to_json(got))
        case Refused():
            _fail(web, 409, 'refused', got.why)
        case Unconfirmed():
            _fail(web, 503, 'unconfirmed', got.why)


def _answer(web: Handler, status: int, value: Json) -> None:
    web.respond(status, {'ok': True, 'value': value})


def _fail(web: Handler, status: int, code: str, message: str) -> None:
    web.respond(status, {'ok': False, 'code': code, 'message': message, 'retry': status >= 500 and code != 'unconfirmed'})

"""The cost guard: spend per paid route per Tether day, and a pause at the daily limit (B1203 phase 3a).

Spend sources, one per route. Each counts every run on this server, also runs that Tether did not start:

  antigravity:vertex      agy transcripts under the Vertex HOME (agy_vertex.py). Only Vertex runs use that HOME.
  antigravity:gemini-key  the ledger that Tether's local Gemini proxy writes, one line per response (gemini_proxy.py).
                          The proxy relays every request of a Gemini-key tab, also turns in tabs that already run.
  codex:foundry           Codex session logs whose provider is Azure (foundry_spend._events), priced from the Azure
                          Retail Prices cache that foundry_spend keeps. The guard never fetches prices.

Prices are not guessed. The Google tables below carry their source page and the day it was read, and each price
row carries the first day it applies, so a price change is a new row. A model with no row is "unpriced".

The guard is a launch gate. With the limit on, a new paid launch, or a task an agent sends to a helper tab on a paid
route, is refused when today's spend is at the limit, or when it cannot be counted in full (an unpriced model, a
response without usage). Turns that Mak types into a running tab are not launches and are not refused. With the
limit off, the guard does not count at launch at all, so a broken counter cannot block a route without a cap.
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import threading
import time

import paths


VERTEX, GEMINI_KEY, FOUNDRY = 'antigravity:vertex', 'antigravity:gemini-key', 'codex:foundry'
NAMES = {VERTEX: 'Vertex AI', GEMINI_KEY: 'Gemini API key', FOUNDRY: 'Azure Foundry'}


def gemini_ledger():
    return paths.CACHE / 'gemini-key-usage'


def _notices():
    return paths.CACHE / 'spend-notices.json'


LEDGER_ENV = 'TETHER_GEMINI_LEDGER'


def _p(input_, cached, output):
    return {'input': input_, 'cached': cached, 'output': output}


# USD per 1M tokens. A family maps to [(first UTC day the price applies, price), ...] in date order. A price can
# carry 'long': (prompt tokens above which the whole request is priced at the second price, that price).
_PRO_31 = {**_p(2.00, 0.20, 12.00), 'long': (200_000, _p(4.00, 0.40, 18.00))}
VERTEX_PRICES = {
    'source': 'cloud.google.com/vertex-ai/generative-ai/pricing, global endpoint, Standard',
    'read': '2026-12-08',
    'families': {
        'gemini-4-neon': [('2000-01-01', _p(3.00, 0.15, 15.00))],
        'gemini-4-hydrogen': [('2000-01-01', _p(1.50, 0.075, 7.50))],
        'gemini-4-carbon': [('2000-01-01', _p(2.00, 0.10, 10.00)), ('2026-12-01', _p(4.00, 0.20, 20.00))],
        'gemini-4-argon': [('2000-01-01', _p(2.00, 0.10, 10.00)), ('2026-12-01', _p(4.00, 0.20, 20.00))],
        'gemini-3.8-flash': [('2000-01-01', _p(0.75, 0.075, 3.75)), ('2027-01-01', _p(1.50, 0.15, 7.50))],
        'gemini-3.7-flash': [('2000-01-01', _p(0.75, 0.075, 3.75)), ('2027-01-01', _p(1.50, 0.15, 7.50))],
        'gemini-3.6-flash': [('2000-01-01', _p(0.75, 0.075, 3.75)), ('2027-01-01', _p(1.50, 0.15, 7.50))],
        'gemini-3.5-flash': [('2000-01-01', _p(1.50, 0.15, 9.00))],
        'gemini-3.1-pro': [('2000-01-01', _PRO_31)],
        'gemini-3.1-flash-lite': [('2000-01-01', _p(0.25, 0.025, 1.50))],
        # Not priced: gemini-3-flash-preview (the page cut off its output price), gemini-pro-orchestrator (not listed).
    },
}
GEMINI_API_PRICES = {
    'source': 'aistudio.google.com/docs/pricing (Gemini API), paid tier, Standard, text input',
    'read': '2026-12-08',
    'families': {
        'gemini-4-neon': [('2000-01-01', _p(3.00, 0.15, 15.00))],
        'gemini-4-hydrogen': [('2000-01-01', _p(1.50, 0.075, 7.50))],
        'gemini-4-carbon': [('2000-01-01', _p(4.00, 0.20, 20.00))],
        'gemini-4-argon': [('2000-01-01', _p(4.00, 0.20, 20.00))],
        'gemini-3.8-flash': [('2000-01-01', _p(0.75, 0.075, 3.75)), ('2027-01-01', _p(1.50, 0.15, 7.50))],
        'gemini-3.6-flash': [('2000-01-01', _p(0.75, 0.075, 3.75)), ('2027-01-01', _p(1.50, 0.15, 7.50))],
        'gemini-3.1-pro': [('2000-01-01', _PRO_31)],
        'gemini-3.1-flash-lite': [('2000-01-01', _p(0.25, 0.025, 1.50))],
        'gemini-3-flash-preview': [('2000-01-01', _p(0.50, 0.05, 3.00))],
        # Not on the page: gemini-3.7-flash, gemini-3.5-flash.
    },
}


def _model_families():
    """Exact model ids (agy's ids, and the Gemini API names) to a price family. No prefix matching."""
    found = {}
    for family, efforts in (('gemini-4-neon', 'low medium high xhigh'), ('gemini-4-hydrogen', 'low medium high xhigh'),
                            ('gemini-4-carbon', 'low medium high'), ('gemini-4-argon', 'low medium high'),
                            ('gemini-3.8-flash', 'low medium high'), ('gemini-3.7-flash', 'low medium high'),
                            ('gemini-3.6-flash', 'low medium high'), ('gemini-3.5-flash', 'low medium')):
        found[family] = family
        found.update({f'{family}-{effort}': family for effort in efforts.split()})
    found.update({'gemini-3.1-pro-low-thinking': 'gemini-3.1-pro', 'gemini-3.1-pro-preview': 'gemini-3.1-pro',
                  'gemini-3.1-flash-lite-preview': 'gemini-3.1-flash-lite', 'gemini-3.1-flash-lite': 'gemini-3.1-flash-lite',
                  'gemini-3-flash-preview': 'gemini-3-flash-preview'})
    return found


MODEL_FAMILIES = _model_families()


# The push at the limit opens Settings › Spend limits (`/chat/?go=spend-limits`, ui/public/sw.js, App.tsx).
GO = 'spend-limits'


class Paused(RuntimeError):
    """A paid route is paused for today. The message says why and what Mak can do."""


def _price(table, model, at):
    """The price row for one model at one moment, or None when the table has none."""
    rows = table['families'].get(MODEL_FAMILIES.get(model))
    if not rows:
        return None
    day = datetime.fromtimestamp(at, timezone.utc).date().isoformat()
    found = None
    for first, price in rows:
        if first <= day:
            found = price
    return found


def gemini_cost(table, model, at, *, fresh, cached, output, prompt):
    """USD for one Gemini response, or None when the model has no price. prompt: every prompt token, for the tier."""
    price = _price(table, model, at)
    if price is None:
        return None
    if 'long' in price and prompt > price['long'][0]:
        price = price['long'][1]
    return (fresh * price['input'] + cached * price['cached'] + output * price['output']) / 1e6


# ---- counting ----

_lock = threading.Lock()
_files = {}  # path -> (mtime_ns, size, parsed rows)


def _parsed(path, parse):
    """Rows of one file, parsed again only when it changed."""
    stat = path.stat()
    key = str(path)
    with _lock:
        hit = _files.get(key)
        if hit and hit[:2] == (stat.st_mtime_ns, stat.st_size):
            return hit[2]
    rows = parse(path)
    with _lock:
        _files[key] = (stat.st_mtime_ns, stat.st_size, rows)
    return rows


def _iso_time(text):
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp()
    except (AttributeError, TypeError, ValueError):
        return None


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _whole(value):
    """True for a token count Tether can read: a whole number, not negative."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


UNREAD = None  # the time of a row with tokens that Tether cannot read: it counts as uncounted


def _vertex_rows(path):
    """(time, model, fresh input, cache reads, output) for each model response with tokens. In agy transcripts
    input_tokens leaves out cache reads, and output_tokens includes thinking (larger than the visible text).
    A row with a token field but no readable time or count gets the time UNREAD, so a format change fails closed."""
    rows = []
    with open(path, 'rb') as handle:
        for line in handle:
            if b'_tokens"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            keys = ('input_tokens', 'cache_read_tokens', 'output_tokens')
            if not any(key in row for key in keys):
                continue
            tokens = [row.get(key, 0) for key in keys]
            at = _iso_time(row.get('created_at'))
            model = row.get('model') if isinstance(row.get('model'), str) else None
            if at is None or not all(_whole(value) for value in tokens):
                rows.append((UNREAD, model, 0, 0, 0))
            elif any(tokens):
                rows.append((at, model, *tokens))
    return rows


def _vertex_files(since):
    import antigravity_provider
    brain = Path(antigravity_provider.VERTEX_HOME) / '.gemini' / 'antigravity-cli' / 'brain'
    for path in brain.glob('*/.system_generated/logs/transcript_full.jsonl'):
        try:
            if path.stat().st_mtime >= since:
                yield path
        except OSError:
            pass


def _blank(table=None):
    state = {'usd': 0.0, 'requests': 0, 'unpriced': [], 'uncounted': 0}
    if table:
        state['prices'] = {'source': table['source'], 'read': table['read']}
    return state


def _vertex(since, until):
    state = _blank(VERTEX_PRICES)
    unpriced = set()
    for path in _vertex_files(since):
        try:
            rows = _parsed(path, _vertex_rows)
        except FileNotFoundError:  # removed since the listing: its spend is gone with it
            continue
        for at, model, fresh, cached, output in rows:
            if at is UNREAD:  # the file changed today; the row may be today's
                state['requests'] += 1
                state['uncounted'] += 1
                continue
            if not since <= at < until:
                continue
            state['requests'] += 1
            usd = gemini_cost(VERTEX_PRICES, model, at, fresh=fresh, cached=cached, output=output, prompt=fresh + cached)
            if usd is None:
                unpriced.add(model or 'an unnamed model')
            else:
                state['usd'] += usd
    state['unpriced'] = sorted(unpriced)
    return state


LEDGER_COUNTS = ('prompt', 'cached', 'tool', 'candidates', 'thoughts')


def _ledger_rows(path):
    """The ledger rows. A line Tether cannot read (torn, no time, a count that is not a whole number) becomes
    {'at': UNREAD, 'uncounted': True}: the proxy wrote it, so it stands for a reply that Google bills."""
    rows = []
    with open(path, 'rb') as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                row = None
            if not (isinstance(row, dict) and isinstance(row.get('at'), (int, float))
                    and not isinstance(row.get('at'), bool)
                    and all(_whole(row[key]) for key in LEDGER_COUNTS if key in row)):
                row = {'at': UNREAD, 'uncounted': True}
            rows.append(row)
    return rows


def _gemini_key(since, until):
    state = _blank(GEMINI_API_PRICES)
    unpriced = set()
    first = datetime.fromtimestamp(since, timezone.utc).date()
    last = datetime.fromtimestamp(until, timezone.utc).date()
    day = first
    while day <= last:
        path = gemini_ledger() / f'{day.isoformat()}.jsonl'
        day += timedelta(days=1)
        try:
            rows = _parsed(path, _ledger_rows)
        except FileNotFoundError:
            continue
        for row in rows:
            if row['at'] is not UNREAD and not since <= row['at'] < until:
                continue
            state['requests'] += 1
            model = row.get('model') if isinstance(row.get('model'), str) else None
            if row.get('uncounted'):
                state['uncounted'] += 1
                continue
            prompt, cached, tool = (_count(row.get(key)) for key in ('prompt', 'cached', 'tool'))
            output = _count(row.get('candidates')) + _count(row.get('thoughts'))
            # promptTokenCount includes the cached tokens; tool-use prompt tokens are input too.
            usd = gemini_cost(GEMINI_API_PRICES, model, row['at'], fresh=max(0, prompt - cached) + tool,
                              cached=min(cached, prompt), output=output, prompt=prompt + tool)
            if usd is None:
                unpriced.add(model or 'an unnamed model')
            else:
                state['usd'] += usd
    state['unpriced'] = sorted(unpriced)
    return state


def _foundry_table(model):
    """The cached Azure price table of one model, with the day it was read, or (None, None). Never fetches."""
    import foundry_spend
    try:
        saved = json.loads(foundry_spend.PRICES_FILE.read_text())
    except (OSError, ValueError):
        return None, None
    if not isinstance(saved, dict):
        return None, None
    models = dict(saved.get('models') or {})
    if saved.get('model') and saved.get('prices'):  # the one-model format before B1104
        models.setdefault(f"gpt-{saved['model']}", {'at': saved.get('at'), 'prices': saved['prices']})
    row = models.get(model) or {}
    table = row.get('prices') if isinstance(row, dict) else None
    if not (isinstance(table, dict) and all(isinstance(table.get(tier), dict) and len(table[tier]) == 4
                                            for tier in ('short', 'long'))):
        return None, None
    at = row.get('at')
    return table, (datetime.fromtimestamp(at, timezone.utc).date().isoformat() if isinstance(at, (int, float)) else None)


def _foundry_files(since, root):
    """Session logs changed since `since`, in every date folder: Codex appends a resumed chat to its first day's file.
    A stat of all logs takes about 50 ms for 10,000 files."""
    for folder, _, names in os.walk(root):
        for name in names:
            if not name.endswith('.jsonl'):
                continue
            path = Path(folder) / name
            try:
                if path.stat().st_mtime >= since:
                    yield path
            except OSError:
                pass


def _foundry(since, until, root=None):
    import foundry_spend
    state = _blank()
    state['prices'] = {'source': 'Azure Retail Prices API, Global Standard (cached by Plan usage)', 'read': None}
    unpriced, read = set(), set()
    for path in _foundry_files(since, Path(root or paths.CODEX / 'sessions')):
        try:
            events = _parsed(path, foundry_spend._events)
        except FileNotFoundError:
            continue
        for stamp, long, input_tokens, cached, cache_write, output, model in events:
            at = _iso_time(stamp)
            if at is None:  # tokens without a readable time, in a log that changed today
                state['requests'] += 1
                state['uncounted'] += 1
                continue
            if not since <= at < until:
                continue
            state['requests'] += 1
            table, day = _foundry_table(model) if model else (None, None)
            if table is None:
                unpriced.add(model or 'an unnamed model')
                continue
            read.add(day)
            # input_tokens includes cached and cache-write tokens; each is priced on its own (foundry_spend.usage).
            tokens = {'input': max(0, input_tokens - cached - cache_write), 'cached': cached,
                      'cache_write': cache_write, 'output': output}
            state['usd'] += sum(tokens[kind] * table['long' if long else 'short'][kind] for kind in tokens) / 1e6
    state['unpriced'] = sorted(unpriced)
    state['prices']['read'] = min((day for day in read if day), default=None)
    return state


COUNTERS = {VERTEX: _vertex, GEMINI_KEY: _gemini_key, FOUNDRY: _foundry}


def today(now=None):
    """(first second of today in the Tether time zone, the local date)."""
    import tether_zone
    now = time.time() if now is None else now
    day = datetime.fromtimestamp(now, tether_zone.zone()).date()
    return tether_zone.day_start(day), day.isoformat()


def spend(route, now=None):
    """Today's spend on one route: {usd, requests, unpriced, uncounted, day, prices}. usd counts priced rows only."""
    now = time.time() if now is None else now
    since, day = today(now)
    try:
        state = COUNTERS[route](since, now + 60)
    except Exception as exc:  # A broken counter must pause a capped route, not let it run uncounted.
        state = _blank()
        state['uncounted'] = 1
        state['error'] = f'Tether could not read the {NAMES[route]} spend files ({exc.__class__.__name__}).'
    state['usd'] = round(state['usd'], 4)
    state['day'] = day
    return state


def unknown(route, state):
    """Why today's spend is not the whole spend, or None. `usd` counts priced rows only, so it is then a lower bound."""
    name = NAMES[route]
    if state['unpriced']:
        return (f'{name} spend today includes {", ".join(state["unpriced"])}, which Tether has no price for '
                f'(prices read {state.get("prices", {}).get("read") or "never"}).')
    if state['uncounted']:
        return state.get('error') or f'{state["uncounted"]} {name} response(s) today had no token usage that Tether can read.'
    return None


def reason(route, state, limit):
    """Why the route is paused, or None. limit: {'limit': bool, 'usd': float} from roles."""
    if not limit['limit']:
        return None
    name = NAMES[route]
    if state['usd'] >= limit['usd']:
        return (f'{name} reached its daily limit: ${state["usd"]:.2f} of ${limit["usd"]:g} today. New paid launches '
                f'on {name} pause until midnight (Tether time), or until Mak raises the limit with the passkey.')
    why = unknown(route, state)
    if why and state['unpriced']:
        return why + (f' While the daily limit is on, new paid launches on {name} pause until a price is added or Mak '
                      'turns the limit off.')
    if why:
        return why + (f' While the daily limit is on, new paid launches on {name} pause, because Tether cannot count '
                      'the spend.')
    return None


def _limit(route, now=None):
    """The limit in force at `now`: a today-only limit ends when the spend count starts the next Tether day."""
    import roles
    return roles._route(roles._stored()['routes'].get(route), now)


def status(route, now=None):
    """The route row: today's spend, the limit and whether new launches are paused. Counts also with the limit off.
    `every_day` is the limit that comes back at midnight while a today-only limit is in force, else None."""
    now = time.time() if now is None else now
    limit = _limit(route, now)
    state = spend(route, now)
    why = reason(route, state, limit)
    return {**state, 'name': NAMES[route], 'limit': limit['limit'], 'limit_usd': limit['usd'],
            'every_day': limit.get('every_day'), 'paused': why is not None, 'reason': why,
            'unknown': unknown(route, state),
            'cap': f'${limit["usd"]:g} a day' if limit['limit'] else 'No cap: the daily limit is off.'}


def check(route, now=None):
    """Refuse a new paid launch on a paused route (raise Paused). With the limit off, nothing is counted.
    Only launches call this: a tab that already runs goes on when a limit is lowered or a today-only raise ends."""
    now = time.time() if now is None else now
    limit = _limit(route, now)
    if not limit['limit']:
        return
    state = spend(route, now)
    why = reason(route, state, limit)
    if why is None:
        return
    _tell_once(route, f'{state["day"]} ${limit["usd"]:g}', why)
    raise Paused(why)


def check_profile(agent, profile):
    """check() for a Codex process that starts on a saved profile: resume, wake, fork, restart or undo of a close."""
    import codex_provider
    if agent == 'codex' and profile == codex_provider.PROFILE:
        check(FOUNDRY)


def check_entry(entry):
    """check() for a running tab, by the route its process started on. Free tabs pass."""
    route = entry_route(entry)
    if route is not None:
        check(route)


def entry_route(entry):
    import codex_provider
    agent = entry.get('agent')
    if agent == 'codex' and entry.get('codex_profile') == codex_provider.PROFILE:
        return FOUNDRY
    if agent == 'antigravity' and entry.get('agy_credential') in ('vertex', 'gemini-key'):
        return f'antigravity:{entry["agy_credential"]}'
    return None


def _tell_once(route, marker, text):
    """Tell Mak once per route per Tether day and limit: after a raise, the route that reaches the new limit tells
    Mak again. The marker is a file: a restart does not repeat the notice."""
    import autonomy
    import roles
    with _lock:
        try:
            seen = json.loads(_notices().read_text(encoding='utf-8'))
            seen = seen if isinstance(seen, dict) else {}
        except (OSError, ValueError):
            seen = {}
        if seen.get(route) == marker:
            return
        seen = {key: value for key, value in seen.items() if key in COUNTERS}
        seen[route] = marker
        _notices().parent.mkdir(parents=True, exist_ok=True)
        autonomy._write(_notices(), json.dumps(seen, sort_keys=True) + '\n')
    import audit
    audit.record('spend.paused', f'{NAMES[route]} paused for today', new=text[:200])
    if roles._NOTIFY is not None:
        try:
            roles._NOTIFY(f'{NAMES[route]} paused', text, go=GO)
        except Exception:  # A failed push must not turn the refusal into a launch.
            pass


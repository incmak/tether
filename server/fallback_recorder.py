"""Save a scrubbed fixture and file a backlog item for a persistent terminal fallback."""
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import fcntl
import getpass
import hashlib
import json
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time

from choice_state import terminal_columns
import paths
import prompt_actions

LOG = logging.getLogger(__name__)
CAPTURE_LIMIT = 64 * 1024
SHAPE_LIMIT = 200
RECENT_LIMIT = 512
DAILY_LIMIT = 5
DAY = 24 * 60 * 60
WITHHELD = 'Screen withheld: sign-in screen.'
NUMBERED = re.compile(r'^[>❯›]?\s*\d+[.)](?:\s+|$)')
HORIZONTAL = re.compile(r'[─━═╌╍┄┅┈┉▔▁]+')  # Claude draws a dialog's top edge with ▔
BOX = re.compile(r'[\u2500-\u257f]')
HINT = re.compile(r'(?:[·•]\s*)?(?:'
                  r'(?:enter|return|esc(?:ape)?|tab|space|backspace|shift\+\w+|ctrl\+\w+|[↑↓←→/]+)\s+'
                  r'(?:to\s+\S|(?:select|confirm|continue|save|submit|edit|open|default|cancel|back|close|'
                  r'interrupt|clear|skip|toggle|switch|adjust|navigate|scroll)\b)'
                  r'|[a-z] to \S|press (?:enter|any key)\b|keyboard:)', re.I)
BREAK = '\x00'  # a row break inside a group of wrapped rows: a name may wrap across it or end at it
PATH_DELIMITER = r'''\s"'\x60<>│┃║'''
_enabled = False
_seen = OrderedDict()
_pending = set()
_handled = OrderedDict()
_lock = threading.Lock()
_jobs = queue.Queue(maxsize=32)
_worker = None


@dataclass
class _Job:
    pane: str
    agent: str
    version: str | None
    kind: str
    digest: str
    screen: str
    attention: dict
    transcript: str | None = None  # read on the worker for a Codex version


def _fold_footer(lines):
    """A footer can wrap across several rows. Fold its paragraph into one hint row."""
    end = next((i + 1 for i in range(len(lines) - 1, -1, -1) if lines[i].strip()), 0)
    start = next((i + 1 for i in range(end - 1, -1, -1) if not lines[i].strip()), 0)
    if (start < end and HINT.match(lines[start].strip())
            and all(not (NUMBERED.match(row.strip()) or BOX.search(row) or row.strip().startswith(('❯', '›', '>')))
                    for row in lines[start + 1:end])):
        return lines[:start] + [' '.join(row.strip() for row in lines[start:end])] + lines[end:]
    return lines


def _options(lines):
    """The rows of the last option list: (first row, last row). The conversation above a dialog is not its shape,
    and a narrow pane can push the dialog's top out of view, so the shape starts at the options."""
    last = next((i for i in range(len(lines) - 1, -1, -1) if NUMBERED.match(lines[i].strip())), None)
    if last is None:
        return None, None
    first = at = last
    while at > 0 and lines[at - 1].strip() and not HORIZONTAL.fullmatch(lines[at - 1].strip()):
        at -= 1
        if NUMBERED.match(lines[at].strip()):
            first = at
    end = last + 1
    while end < len(lines) and lines[end].strip() and not HORIZONTAL.fullmatch(lines[end].strip()):
        end += 1
    return first, end


def _skeleton(lines):
    """The kinds of rows from the last option list down, as a sorted set. A preview box beside the options changes
    their order and count with the pane width, and a question changes the number of options, so neither counts.
    The rows above the options (conversation, question text, a dialog title) are left out: a narrow pane pushes
    them out of view. So two unverified dialogs with the same footer and row kinds in one version are one shape."""
    lines = _fold_footer(lines)
    first, end = _options(lines)
    found = set()
    for at, raw in enumerate(lines[first or 0:], first or 0):
        row = raw.strip()
        if not row:
            continue
        if HORIZONTAL.fullmatch(row):
            found.add('rule')
            continue
        if first is not None and at < end:
            found.add('option')  # an option row, or a label that wrapped onto the next row
        elif BOX.search(row):
            continue
        elif HINT.match(row):
            # Claude leaves "ctrl+g to edit in Vim" out of a narrow footer (claude_2.1.330_ask_multi2 at 44 columns).
            phrases = [' '.join(part.split()) for part in row.split('·')]
            found.add('hint ' + re.sub(r'\d+', '#', ' · '.join(
                part for part in phrases if part and not re.match(r'(?:ctrl|alt|meta|cmd)\+', part, re.I))))
        elif row in ('❯', '›', '>', '»'):
            found.add('prompt')
        elif row.startswith(('❯', '›', '>')):
            found.add('cursor')
        elif first is None:
            found.add('text')  # a menu's text rows are its question and notes; other screens keep them
    return sorted(found)


def _title(lines):
    """The rows of the paragraph under the rule above the options, such as ["Switch model?", ...], or []."""
    first, _ = _options(lines)
    rule = next((i for i in range((first or 0) - 1, -1, -1) if HORIZONTAL.fullmatch(lines[i].strip())), None)
    if rule is None:
        return []
    rows = []
    for row in lines[rule + 1:first]:
        if not row.strip():
            break
        rows.append(' '.join(row.split()))
    return rows


def shape_digest(agent, version, kind, lines):
    tail = [prompt_actions.plain(row) for row in list(lines)[-30:]]
    shape = [agent, version, kind, _skeleton(tail)]
    return hashlib.sha256(json.dumps(shape, ensure_ascii=False).encode()).hexdigest()


def enable(flag=True):
    global _enabled
    _enabled = flag


def _kind(status):
    att = status.get('attention')
    if status.get('approval') or not isinstance(att, dict) or 'askBridge' in att:
        return None
    if att.get('reason') == 'menu' and not att.get('menu_verified'):
        return 'unverified-menu'
    if att.get('reason') == 'no-input-box':
        return 'no-input-box'
    return None


def observe(entry, status, styled_screen, *, now=None):
    # A canary tab is a throwaway test of a new agent version: the canary files its own refusals.
    if not _enabled or entry.get('canary'):
        return
    try:
        pane = entry['id']
        kind = _kind(status)
        if kind is None:
            with _lock:
                _seen.pop(pane, None)
            return
        import terminal_input
        agent = entry['agent']
        # A Codex entry without a version reads it from the transcript: the worker does that, off this request.
        version = terminal_input._agent_version(entry) if entry.get('agent_version') else None
        transcript = entry.get('transcript') if version is None and agent == 'codex' else None
        # Until the worker knows the version, the process stands in for it: an update restarts the agent.
        marker = version or (f'process {entry.get("owner_pid")} {entry.get("process_start")}' if transcript else None)
        plain = prompt_actions.plain(styled_screen)
        digest = shape_digest(agent, marker, kind, plain.rstrip().splitlines())
        now = time.monotonic() if now is None else now
        with _lock:
            previous = _seen.get(pane)
            if previous is None or previous[0] != digest:
                _seen[pane] = (digest, now)
                _seen.move_to_end(pane)
                if len(_seen) > RECENT_LIMIT:
                    _seen.popitem(last=False)
                return
            _seen.move_to_end(pane)
            if now - previous[1] < terminal_input.ATTENTION_DELAY or digest in _pending:
                return
            if digest in _handled:
                retry_at = _handled[digest]
                if retry_at is None or time.time() < retry_at:
                    _handled.move_to_end(digest)
                    return
            job = _Job(pane, agent, version, kind, digest, styled_screen, deepcopy(status['attention']), transcript)
            _submit(job)
            _pending.add(digest)
    except queue.Full:
        pass
    except Exception:
        LOG.exception('Could not queue terminal fallback.')


def _submit(job):
    global _worker
    if _worker is None:
        worker = threading.Thread(target=_work, name='terminal-fallbacks', daemon=True)
        worker.start()
        _worker = worker
    _jobs.put_nowait(job)


def _work():
    while True:
        job = _jobs.get()
        try:
            retry_at = record(job)
            with _lock:
                _handled[job.digest] = retry_at
                _handled.move_to_end(job.digest)
                if len(_handled) > RECENT_LIMIT:
                    _handled.popitem(last=False)
        except Exception:
            LOG.exception('Could not record terminal fallback.')
            with _lock:  # try again in an hour, not on every sample
                _handled[job.digest] = time.time() + 3600
        finally:
            with _lock:
                _pending.discard(job.digest)
            _jobs.task_done()


def _pane_size(pane, run):
    try:
        result = run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{pane_width}\t#{pane_height}'],
                     check=True, capture_output=True, text=True, timeout=5)
        width, height = map(int, result.stdout.strip().split('\t'))
        if result.returncode == 0 and width > 0 and height > 0:
            return width, height
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None, None


def spread(name):
    """A pattern for a name that may wrap at a row break between any two of its characters."""
    return f'{BREAK}?'.join(map(re.escape, name))


def _scrubber(width):
    homes = sorted({str(paths.HOME), os.path.realpath(paths.HOME)} - {'/'}, key=len, reverse=True)
    hosts = {host for host in (socket.gethostname(), socket.getfqdn()) if len(host) > 2 and host.lower() != 'localhost'}
    user = spread(getpass.getuser())
    # A dot ends a name ("~/me." and "~/me.bak" both lose the home part), and so does a row break.
    path_end = rf'(?:(?={BREAK})|(?![\w-]))'
    temp = spread('/') + f'(?:{spread("private/")}{BREAK}?)?' + spread('tmp/')
    patterns = [rf'''(?P<temp>(?<="){temp}[^"]+(?=")|(?<='){temp}[^']+(?=')'''
                rf'|{temp}(?:\\[ \t]|[^{PATH_DELIMITER}])+)']
    if homes:
        patterns.insert(0, '(?P<home>' + '|'.join(map(spread, homes)) + ')' + path_end)
    if hosts:
        patterns.append('(?P<host>(?i:' + '|'.join(map(spread, sorted(hosts, key=len, reverse=True))) + '))')
    if user:
        # The slash beside the name may sit on the row before or after a row break.
        patterns.append(rf'(?P<user>(?:(?<=/)|(?<=/{BREAK})){user}{path_end}|(?<![\w.-]){user}(?={BREAK}?/))')
    private = re.compile('|'.join(patterns))
    replacements = {'home': '~', 'temp': '/tmp/…', 'host': 'HOST', 'user': 'USER'}

    def scrub_group(group):
        visible = []
        offsets = []
        start = 0
        for sgr in prompt_actions.SGR.finditer(group):
            for index in range(start, sgr.start()):
                visible.append(BREAK if group[index] == '\n' else group[index])
                offsets.append(index)
            start = sgr.end()
        for index in range(start, len(group)):
            visible.append(BREAK if group[index] == '\n' else group[index])
            offsets.append(index)
        parts, start = [], 0
        for match in private.finditer(''.join(visible)):
            left, right = offsets[match.start()], offsets[match.end() - 1] + 1
            parts.extend((group[start:left], replacements[match.lastgroup], '\n' * group.count('\n', left, right)))
            start = right
        parts.append(group[start:])
        return ''.join(parts)

    def scrub(text):
        groups, rows = [], []
        for row in prompt_actions.OSC.sub('', text).split('\n'):
            rows.append(row)
            if width is None or terminal_columns(prompt_actions.plain(row)) < width:
                groups.append(scrub_group('\n'.join(rows)))
                rows.clear()
        if rows:
            groups.append(scrub_group('\n'.join(rows)))
        return '\n'.join(groups)

    return scrub


def _write(path, content):
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_json(path, data):
    _write(path, (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode())


def _save_capture(path, screen):
    content = screen.encode()[:CAPTURE_LIMIT]
    # A byte limit can split a UTF-8 character.
    _write(path, content.decode(errors='ignore').encode())


def _capture(job, folder, run):
    from claude_canary import SIGN_IN, _redact_card
    width, height = _pane_size(job.pane, run)
    plain = prompt_actions.plain(job.screen)
    if SIGN_IN.search(''.join(plain.split())):
        styled = plain = WITHHELD + '\n'
        attention = _redact_card(job.attention, lambda _: WITHHELD)
        attention['reason'] = job.attention['reason']
    else:
        # Only a row as wide as the widest row can wrap onto the next. The pane may have resized since the capture.
        scrub = _scrubber(max((terminal_columns(row) for row in plain.splitlines()), default=0) or None)
        styled, plain = scrub(job.screen), scrub(plain)
        attention = _redact_card(job.attention, scrub)
    tail = _fold_footer(plain.splitlines()[-30:])
    hint = next((' '.join(row.split()) for row in reversed(tail) if HINT.match(row.strip())), '')
    # A dialog's title, such as "Switch model?": many dialogs share one footer.
    title = next(iter(_title(tail)), '')
    card = prompt_actions.plain(attention.get('text', '')).splitlines()
    # Without a footer or title, the bottom row names the screen best (a full-screen program's status line).
    label = ' · '.join(part for part in (title[:60], hint) if part) or next(
        (' '.join(row.split()) for row in reversed(card) if row.strip()), '')
    folder.mkdir(mode=0o700, exist_ok=True)
    _save_capture(folder / 'screen.ansi', styled)
    _save_capture(folder / 'screen.txt', plain)
    return dict(pane_width=width, pane_height=height, attention=attention, label=label[:80])


def _meta(folder, shape):
    _write_json(folder / 'meta.json', {key: val for key, val in shape.items()
                                      if key != 'label'})


def _file(job, shape, folder, index, save, clock, file_item):
    """index['filed'] maps each digest ever filed to its item. It outlives the 200 captures and grows by at most
    DAILY_LIMIT a day. An entry stays pending from the ID reservation until backlog.add returns."""
    import backlog
    filings, filed = index['filings'], index['filed']
    item = filed.get(job.digest)
    if item and item.get('pending'):
        # The worker stopped after the reservation: the backlog may or may not have saved the item.
        if file_item is None and backlog.has_id(item['id']):
            del item['pending']
        else:
            filings.pop(item['id'], None)
            del filed[job.digest]
            item = None
        save()
    shape['backlog_id'] = item and item['id']
    _meta(folder, shape)
    if item:
        return None
    if len(filings) >= DAILY_LIMIT:
        return min(filings.values()) + DAY

    def reserve(line):
        identifier = 'B' + backlog.ID.search(line)[1]
        filed[job.digest] = {'id': identifier, 'pending': True}
        filings[identifier] = clock()
        shape['backlog_id'] = identifier
        save()

    title = f'Terminal fallback: {job.agent} {job.version or "unknown version"} {shape["label"]}'.rstrip()
    details = (f'Kind: {job.kind}', f'Capture: {folder}', f'Digest: {job.digest}',
               'Add a fixture under server/fixtures/ from the capture and make the card readable, '
               'or explain why it must stay a fallback.')
    (file_item if file_item is not None else backlog.add)(
        title, source='fallback recorder', project=os.environ.get('TETHER_FALLBACK_PROJECT') or 'tether',
        details=details, literal=True, before_write=reserve)
    del filed[job.digest]['pending']
    save()
    _meta(folder, shape)
    return None


def record(job, *, run=subprocess.run, file_item=None, clock=time.time):
    """Record one sample. Return the time to revisit a shape blocked by the filing cap."""
    if job.transcript:
        import terminal_input
        version = terminal_input._agent_version({'agent': job.agent, 'transcript': job.transcript})
        lines = prompt_actions.plain(job.screen).rstrip().splitlines()
        job = replace(job, version=version, digest=shape_digest(job.agent, version, job.kind, lines), transcript=None)
    root = Path(os.environ.get('TETHER_FALLBACKS') or paths.CACHE / 'fallbacks')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = root / job.digest[:16]
    index_file = root / 'index.json'
    fd = os.open(root / '.lock', os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            index = json.loads(index_file.read_text(encoding='utf-8'))
        except FileNotFoundError:
            index = {'shapes': {}, 'filings': {}}
        index.setdefault('filed', {})
        now = clock()
        stamp = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec='microseconds')
        shapes = index['shapes']
        shape = shapes.get(job.digest)
        if shape is None:
            shape = _capture(job, folder, run)
            shape.update(agent=job.agent, version=job.version, kind=job.kind, digest=job.digest,
                         first_time=stamp, count=0, backlog_id=None)
        shape.update(last_time=stamp, count=shape['count'] + 1)
        # Reinsert so a later observation wins ties in the clock.
        shapes.pop(job.digest, None)
        shapes[job.digest] = shape
        dropped = sorted(shapes, key=lambda digest: shapes[digest]['last_time'])[:-SHAPE_LIMIT]
        for digest in dropped:
            del shapes[digest]
        cutoff = clock() - DAY
        index['filings'] = {item: filed for item, filed in index['filings'].items() if filed > cutoff}

        def save():
            _write_json(index_file, index)

        _meta(folder, shape)
        save()
        for digest in dropped:
            stale = root / digest[:16]
            if re.fullmatch(r'[0-9a-f]{64}', digest) and stale.exists():
                shutil.rmtree(stale)
        if job.digest in shapes:
            return _file(job, shape, folder, index, save, clock, file_item)
        return None

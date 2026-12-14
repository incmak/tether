"""Two-way sync between a backlog item and one GitHub issue or pull request (B1459).

Only an item someone links is synced: `agent_backlog_cli.py github link B12 owner/repo#34 --as LOGIN`. Linking is
the consent to post: from then on the item's new notes and its done result go to the issue as LOGIN, the gh account
named when linking. Without --as the link only says what it would do. A sync while gh is signed in as anyone else
posts nothing. What the item already holds when it is linked (its notes, a done result) is never posted, and a
finished item never closes the issue. The link is a detail line `  - GitHub: owner/repo#34` plus an entry in backlog/github.json. Both must be there:
a hand-written line alone, or a removed line, syncs nothing.

A sync does, in order:
1. Read the issue and the comments written or edited since the last sync (GET only).
2. Pull: a comment from the repository's owner, a member or a collaborator, written after the link, becomes a detail
   line `  - GitHub @login: text`. Others are skipped: their text would reach agents that read the backlog.
3. Push: each new note becomes a comment, scrubbed of paths, host names, panes and chat IDs. Each name and word is
   looked up in DNS: one with a private address goes. A line that still holds one after the scrub, or whose names
   DNS did not all answer for in time, is refused, and nothing is posted.
4. Done: a ticked item comments its result and closes the issue at most once (a pull request only gets the comment).
   The close is recorded as pending, with the issue's newest event ID, before it is sent. When gh does not confirm it
   (a timeout, a 502), the next sync reads the issue's events: a close with a higher ID means it landed, and a reopen
   since then stands; no such close means it did not land, and the close is sent again.
5. State: a closed issue or a merged pull request ticks the item. A pull request closed without a merge only adds a
   note: done would free the items that wait on it (B1458).

Account: each sync and link reads one token with `gh auth token`, checks that it is the linked account, and sends every
call with that token (GH_TOKEN) to github.com (--hostname, whatever GH_HOST says), so switching gh accounts during a
sync cannot post as the new account.

When: the CLI syncs after `detail` and `done` on a linked item, and the server (watch) syncs an item within CHECK
seconds of a change to it in the browser, and every item every POLL seconds for comments and state. A rate limit
stops the pass and pauses all syncs (GitHub: wait, do not retry at once).

No echo: github.json keeps the hashes of lines already sent and the IDs of comments already seen. Each posted comment
carries a hidden marker with its line's hash, so a sync that stopped between the post and the save finds its own
comment on the next run and does not post it again. Pulled lines that are already there are not added twice. The
comment read overlaps the last one by OVERLAP seconds (GitHub's since is whole seconds); seen IDs drop the repeats.
The link records the highest comment ID, read from the last comment page: only higher IDs are pulled (IDs only grow).

The network runs outside the backlog lock. Local changes re-find the item by its ID under the lock. A separate lock,
github.lock, keeps two syncs from posting the same line twice."""
import calendar
import contextlib
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import threading
import time

import audit
import backlog
from projects import ProjectError, _read, _write, invalid

LINK = re.compile(r'  - GitHub: ([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})#([0-9]{1,9})$')
NOTE = re.compile(r'  - GitHub: [A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}#[0-9]{1,9} .+$')  # a state note (step 5)
PULLED = re.compile(r'\s+- GitHub @')
REF = re.compile(r'(?:https://github\.com/)?([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})(?:#|/issues/|/pull/)([0-9]{1,9})/?')
MARKER = re.compile(r'<!-- tether-backlog B([0-9]+) ([0-9a-f]{16}) -->')
TRUSTED = {'OWNER', 'MEMBER', 'COLLABORATOR'}
PULL_CHARS = 500  # a pulled comment becomes one line of at most this many characters
PAGES = 50  # comment pages read per sync, 100 each; more new comments than this refuse the sync
GH_TIMEOUT = 30
DNS_WAIT = 3  # seconds for all host name lookups of one scrub; a name with no answer by then refuses the post
DNS_NAMES = 1000  # names looked up in one scrub; a line with more refuses
OVERLAP = 60  # seconds the comment read reaches back before the newest change already seen
CHECK = 15  # seconds between the server's looks for changed linked items
POLL = 300  # seconds between syncs of every linked item, for comments and state. 3 calls each: far under 5000 an hour

# What never leaves the machine. The scrub replaces each; a body that still matches PRIVATE is refused.
ROOTS = r'(?:home|Users|root|srv|tmp|var|mnt|opt|private|run|media|data|workspace|nix)'
HOSTS = r'(?:ts\.net|local|localdomain|internal|intranet|lan|home|corp|home\.arpa)'
SOURCE = re.compile(r'\s*\((?:claude|codex|antigravity|[^()\s·]+(?= · ))(?: · [^()]*)?\)')  # who did it, any agent
WHO = re.compile(r'\s*\((?:[^()\s]+|[^()]* · [^()]*)\)$')  # a Done line's trailing who: (GitHub), (mak), (x · y)
IPV6 = (r'(?<![\w:.])(?:(?:[0-9A-Fa-f]{1,4}:){3,7}[0-9A-Fa-f]{1,4}'
        r'|(?:[0-9A-Fa-f]{1,4}:)*[0-9A-Fa-f]{0,4}::(?:[0-9A-Fa-f]{1,4}:)*[0-9A-Fa-f]{0,4})(?:%\w+)?(?![\w:])')
SCRUB = [
    (re.compile(r'\bfile:/{0,3}[^\s`\'")\]]*', re.I), '[path]'),
    (re.compile(rf'(?<![\w.~/])(?:~(?=/)|/{ROOTS}\b)(?:/[^\s`\'")\]]*)?'), '[path]'),
    (re.compile(r'\bpane %[0-9]+\b|(?<![\w%])%[0-9]+\b'), '[pane]'),
    (re.compile(r'\btmux \$[0-9]+\b'), '[tmux]'),
    # Chat IDs are UUIDs or hold a digit or dash (B1496: 934 of 935 in the backlog are UUIDs, the other ghost-N-N).
    # Any word of 4 or more after "chat" goes too; a short plain word ("chat app") is English and stays.
    (re.compile(r'\bchat (?:[0-9A-Za-z_-]{4,}|(?=[0-9A-Za-z_-]*[0-9_-])[0-9A-Za-z_-]{1,3})(?![\w-])'
                r'|(?<=· )chat [0-9A-Za-z_-]+'), '[chat]'),
    (re.compile(r'\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b'), '[id]'),
    (re.compile(rf'\b[\w-]+(?:\.[\w-]+)*\.{HOSTS}\b', re.I), '[host]'),
    (re.compile(r'\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?::[0-9]+)?\b'), '[address]'),
    (re.compile(IPV6), '[address]'),
]
PRIVATE = re.compile(rf'/{ROOTS}/|~/|file:/|%[0-9]|\btmux \$|\.{HOSTS}\b|· chat |\bchat [\w-]*[0-9_-]|{IPV6}|'
                     r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', re.I)
# A name DNS may know, in any script: dotted or one label. Only host-shaped ones are looked up (_candidates).
LABEL = r'[^\W_](?:(?:[^\W_]|-){0,61}[^\W_])?'
NAME = re.compile(rf'(?<![\w.-]){LABEL}(?:\.{LABEL})*(?![\w-])')
REMOTE = re.compile(r'\b(?:ssh|scp|sftp|mosh|rsync)\b([^,;:()\n]{0,80})', re.I)  # the clause after the command
NEGATIVE = {getattr(socket, code) for code in ('EAI_NONAME', 'EAI_NODATA') if hasattr(socket, code)}
RATE = re.compile(r'rate limit|HTTP 429|abuse detection', re.I)


class SyncError(Exception):
    pass


class Unsure(SyncError):
    """gh stopped before GitHub answered: the write may or may not have happened."""


class RateLimited(SyncError):
    """GitHub refused for its rate limit. Callers stop and wait instead of trying the next item."""


# GitHub through the gh command line: its sign-in, no prompts, a time limit. run is injectable for tests.

def _env(token=None):
    env = {**os.environ, 'GH_PROMPT_DISABLED': '1', 'GH_NO_UPDATE_NOTIFIER': '1', 'NO_COLOR': '1'}
    if token:
        env['GH_TOKEN'] = token
    return env


def token(run=None):
    """gh's token for github.com, read once per sync. Every call of that sync sends it: they all act as one account."""
    run = run or subprocess.run
    try:
        done = run(['gh', 'auth', 'token', '--hostname', 'github.com'], capture_output=True, text=True,
                   timeout=GH_TIMEOUT, env=_env())
    except FileNotFoundError:
        raise SyncError('The GitHub command line (gh) is not installed. Install it and run: gh auth login') from None
    except (OSError, subprocess.TimeoutExpired):
        raise SyncError('gh did not give its sign-in. Run: gh auth status') from None
    value = (done.stdout or '').strip()
    if done.returncode or not value or any(c.isspace() for c in value):
        raise SyncError('gh is not signed in to github.com. Run: gh auth login')  # never quote the output: a token
    return value


def gh(method, path, body=None, run=None, token=None, include=False):
    """The JSON answer. With include, (answer, headers): gh prints the headers first."""
    run = run or subprocess.run  # looked up per call, so a test's patch of subprocess.run holds
    env = _env(token)
    args = ['gh', 'api', '--hostname', 'github.com', '--method', method, path]  # the host token() read for
    if include:
        args.append('--include')
    if body is not None:
        args += ['--input', '-']  # the body goes on stdin as JSON; never -F, which reads @file
    try:
        done = run(args, input=None if body is None else json.dumps(body), capture_output=True, text=True,
                   timeout=GH_TIMEOUT, env=env)
    except FileNotFoundError:
        raise SyncError('The GitHub command line (gh) is not installed. Install it and run: gh auth login') from None
    except subprocess.TimeoutExpired:
        raise Unsure('GitHub took too long. Run the sync again.') from None
    except OSError as exc:
        raise SyncError(f'gh did not run ({exc.strerror or exc}).') from None
    if done.returncode:
        line = next((l.strip() for l in (done.stderr or '').splitlines() if l.strip()), f'gh failed ({done.returncode})')
        raise (RateLimited if RATE.search(done.stderr or '') else SyncError)(f'GitHub: {line[:200]}')
    out, headers = done.stdout or '', ''
    if include:
        headers, out = (re.split(r'\r?\n\r?\n', out, maxsplit=1) + [''])[:2]  # text mode turns \r\n into \n
    try:
        return (json.loads(out or 'null'), headers) if include else json.loads(out or 'null')
    except ValueError:
        raise SyncError('GitHub gave an answer that was not JSON.') from None


def parse_ref(text):
    """owner/repo#34, or an issue or pull request URL, as (repo, number)."""
    found = REF.fullmatch((text or '').strip())
    if not found:
        raise invalid('Write the issue as owner/repo#34 or its GitHub URL.')
    return f'{found[1]}/{found[2]}', int(found[3])


def _host_names():
    """This machine's names, the names in /etc/hosts and the hosts in ~/.ssh/config, at least 3 characters: none may
    reach GitHub. Names under the DNS search domains and names that resolve to a private address go too (scrub)."""
    names = {socket.gethostname(), socket.getfqdn()}
    for path, pick in (('/etc/hosts', lambda words: words[1:]),
                       (os.path.expanduser('~/.ssh/config'),
                        lambda words: words[1:] if words[:1] and words[0].lower() in ('host', 'hostname') else [])):
        try:
            for line in _read(path, 256 * 1024).splitlines():
                names.update(word for word in pick(line.split('#')[0].split()) if not set(word) & set('*?!%'))
        except OSError:
            pass
    parts = {part for name in names for part in [name, name.split('.')[0]]}
    return sorted((name for name in parts if len(name) >= 3 and not name.lower().startswith(('localhost', 'ip6-'))
                   and name.lower() not in ('localdomain', 'broadcasthost')), key=len, reverse=True)


def _search_names():
    """The DNS search domains of this machine (/etc/resolv.conf), sorted."""
    try:
        text = _read('/etc/resolv.conf', 64 * 1024)
    except OSError:
        return []
    out = set()
    for line in text.splitlines():
        words = line.split('#')[0].split()
        if words[:1] in (['search'], ['domain']):
            out.update(word.strip('.').lower() for word in words[1:] if '.' in word.strip('.'))
    return sorted(out)


def _search_domains():
    """Patterns for names under the search domains: private hosts, on any domain."""
    return [re.compile(rf'(?<![\w-])(?:[\w-]+\.)*{re.escape(name)}(?![\w-])', re.I) for name in _search_names()]


def _addresses(name):
    """The addresses DNS gives for a name, [] when DNS says it has none, or None when DNS did not say (EAI_AGAIN, a
    failed server): not knowing is not a public answer."""
    try:
        return [row[4][0] for row in socket.getaddrinfo(name, None)]
    except socket.gaierror as exc:
        return [] if exc.errno in NEGATIVE else None
    except UnicodeError:
        return []  # no IDNA form: this machine cannot look it up, so no host here has it
    except OSError:
        return None


def _candidates(text):
    """The host-shaped names in text: dotted, holding a digit (ip-10-0-0-5), after user@, or the target of ssh, scp,
    sftp, mosh or rsync (the words up to the end of that clause). Other prose stays off the network: a resolver may
    forward each query upstream, even when the post is refused."""
    targets = {found.start() for clause in REMOTE.finditer(text) for found in NAME.finditer(text, *clause.span(1))}
    out = set()
    for found in NAME.finditer(text):
        name = found.group(0).lower()
        if ('.' in name or any(c.isdigit() for c in name) or text[found.start() - 1:found.start()] == '@'
                or found.start() in targets) and not _numeric(name):
            out.add(name)
    return sorted(out)


def _numeric(name):
    """Whether getaddrinfo would read the name as an address (1496, 0x10, 10.1): a number, not a host."""
    try:
        socket.inet_aton(name)
        return True
    except OSError:
        return False


def _private_names(text):
    """The host-shaped names in text that resolve to an address that is not public: a VPN, a LAN, a cloud network,
    /etc/hosts. That catches a private host under a custom domain that no list names. Looked up on each scrub, never
    cached: a name can move from a public address to a private one. Refuses when DNS does not answer for every name
    within DNS_WAIT, or fails for one, rather than post a name it could not check."""
    domains = _search_names()
    # Each name as the resolver would try it, written in full (a trailing dot: no search list, one answer each). A
    # dotted name as it is, and every name under each search domain. One label alone is never asked: a resolver
    # cannot place it (systemd-resolved says EAI_AGAIN), and /etc/hosts names are in _host_names.
    queries = {name: ([f'{name}.'] if '.' in name else []) + [f'{name}.{domain}.' for domain in domains]
               for name in _candidates(text)}
    asks = sorted({query for found in queries.values() for query in found})
    if len(asks) > DNS_NAMES:
        raise SyncError(f'A line holds more than {DNS_NAMES} names to check. Nothing was posted.')
    answers, todo = {}, list(asks)
    lock = threading.Lock()

    def work():
        while True:
            with lock:
                if not todo:
                    return
                name = todo.pop()
            found = _addresses(name)
            with lock:
                answers[name] = found
    threads = [threading.Thread(target=work, daemon=True) for _ in range(min(16, len(asks)))]
    for thread in threads:
        thread.start()
    end = time.monotonic() + DNS_WAIT
    for thread in threads:
        thread.join(max(0.0, end - time.monotonic()))
    with lock:
        answers = dict(answers)
    if len(answers) < len(asks) or None in answers.values():
        raise Unsure('DNS did not answer for every name in a line. Nothing was posted. Sync again.')

    def private(address):
        try:
            return not ipaddress.ip_address(address.split('%')[0]).is_global
        except ValueError:
            return True
    return sorted((name for name, found in queries.items() if any(private(address) for query in found
                                                                     for address in answers[query])),
                  key=len, reverse=True)


def _private_patterns():
    """The private words the repository's leak gate blocks (git config tether.leakPattern): Mak's names and hosts."""
    try:
        done = subprocess.run(['git', '-C', os.path.dirname(os.path.abspath(__file__)), 'config', '--get-all',
                               'tether.leakPattern'], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    out = []
    for value in done.stdout.splitlines():
        try:
            out.append(re.compile(rf'[\w.-]*(?:{value})[\w.-]*', re.I) if value.strip() else None)
        except re.error:
            out.append(re.compile(re.escape(value), re.I))
    return [pattern for pattern in out if pattern]


def scrub(text):
    """The text with private paths, host names, panes, chat IDs and agent metadata removed. Refuses what is left over."""
    text = SOURCE.sub('', text)
    for pattern, place in SCRUB:
        text = pattern.sub(place, text)
    hosts = [re.compile(rf'(?<![\w-]){re.escape(name)}(?![\w-])', re.I) for name in _host_names()]
    hosts += _private_patterns() + _search_domains()
    for host in hosts:
        text = host.sub('[host]', text)
    for name in _private_names(text):
        text = re.sub(rf'(?<![\w.-]){re.escape(name)}(?![\w-])', '[host]', text, flags=re.I)
    text = text.strip()
    if PRIVATE.search(text) or any(host.search(text) for host in hosts):
        raise SyncError('A line still holds a private path, host, pane or chat ID after the scrub. Nothing was posted.')
    return text


def _hash(text):
    return hashlib.sha256(' '.join(text.split()).encode('utf-8', 'surrogatepass')).hexdigest()[:16]


# github.json: {"B12": {"repo", "number", "kind", "sent": [hash], "seen": [comment id], "closed": bool (the issue was
# closed for this done, by us or by GitHub), "noted": GitHub's last state acted on, "linked": the issue's updated_at
# when linked (older comments are not pulled), "since": the newest comment change seen}}

def _state_path():
    return backlog.folder() / 'github.json'


def load():
    try:
        data = json.loads(_read(_state_path(), 4 * 1024 * 1024) or '{}')
    except (OSError, ValueError):
        raise SyncError('backlog/github.json cannot be read. Fix or remove it, then link again.') from None
    return data if isinstance(data, dict) else {}


def _save(data):
    _write(_state_path(), json.dumps(data, indent=1, sort_keys=True) + '\n')


@contextlib.contextmanager
def _sync_lock():
    backlog.folder().mkdir(mode=0o700, parents=True, exist_ok=True)
    # Raw flock: backlog/ is writable to Codex tabs, so file_lock.py does not fit (B605). Mode 0200, opened write-only,
    # as backlog.py's .backlog-seen.lock: a sandbox cannot open it read-only to hold it.
    handle = os.open(backlog.folder() / 'github.lock', os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o200)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def _ref(query):
    found = backlog.ID_QUERY.fullmatch(backlog._one_line(query))
    if not found:
        raise invalid('Write the item ID, like B12.')
    return int(found[1])


def _block(number):
    """The item's lines and whether it is in BACKLOG.md (False: in DONE.md), or (None, False) when it is in neither."""
    lines = backlog._lines(backlog.read()['text'])
    for archived, source in ((False, lines), (True, None)):
        if archived:
            source = backlog._lines(backlog._file_text(backlog._read_archive() or b''))
        for at, line in enumerate(source):
            found = backlog.ITEM.fullmatch(line)
            ident = found and backlog.ID.search(line)
            if ident and int(ident[1]) == number:
                return source[at:backlog._item_end(source, at)], not archived
    return None, False


def _link_of(block):
    return next(((f'{m[1]}/{m[2]}', int(m[3])) for line in block[1:] if (m := LINK.fullmatch(line))), None)


def _control(line):
    """A line that steers the backlog or the sync, not a note for the issue. Exact forms only: a note that starts the
    same way, like "Needs: access to logs", is still a note (backlog.py STATUS, PRIORITY, TARGET, NEEDS, LOST)."""
    return bool(backlog.STATUS.match(line) or backlog.PRIORITY.fullmatch(line) or backlog.TARGET.fullmatch(line)
                or backlog.NEEDS.fullmatch(line) or line.lstrip().startswith(backlog.LOST)
                or LINK.fullmatch(line) or NOTE.fullmatch(line) or PULLED.match(line))


def _outgoing(block):
    """The item's detail lines that are notes for the issue: (hash, text)."""
    return [(_hash(line.strip()), re.sub(r'^[-*] ', '', line.strip()))
            for line in block[1:] if line.strip() and not _control(line)]


def _done_result(block):
    """The result of the item's last Done line, without its date and who."""
    for line in reversed(block[1:]):
        found = backlog.DONE_AT.fullmatch(line)
        if found:
            return WHO.sub('', found[2] or '') or 'finished'
        if line.lstrip().startswith('- Done:'):
            return WHO.sub('', line.split(':', 1)[1].strip()) or 'finished'
    return 'finished'


def _finished(block):
    return backlog.ITEM.fullmatch(block[0])[1] != ' '


def _edit(number, change):
    """change(lines, at, end) on the item in BACKLOG.md, else in DONE.md, under the backlog lock. Returns its result."""
    missing = object()

    def in_list(lines):
        try:
            at = backlog._by_id(lines, number, need_open=False)
        except ProjectError:
            return missing
        return change(lines, at, backlog._item_end(lines, at))
    result = backlog._change(in_list, audit_action=False)
    if result is not missing:
        return result
    with backlog._locked():
        path = backlog.folder() / 'DONE.md'
        if path.is_symlink():
            raise invalid('The backlog archive is a link. Tether does not open it.')
        lines = backlog._file_text(backlog._read_archive() or b'').split('\n')
        for at, line in enumerate(lines):
            ident = backlog.ITEM.fullmatch(line) and backlog.ID.search(line)
            if ident and int(ident[1]) == number:
                result = change(lines, at, backlog._item_end(lines, at))
                _write(path, '\n'.join(lines))
                return result
    raise invalid(f'B{number} is not in the backlog or DONE.md.')


def _add_lines(number, new):
    """Put lines under the item, in the list or in DONE.md. A line the item already has is not added again."""
    def change(lines, at, end):
        have = set(lines[at:end])
        lines[end:end] = [line for line in new if line not in have]
    _edit(number, change)


def _login(run, token=None):
    me = gh('GET', 'user', run=run, token=token)
    login = me.get('login') if isinstance(me, dict) else None
    if not isinstance(login, str) or not login:
        raise SyncError('GitHub did not say which account gh is signed in as. Run: gh auth status')
    return login


def link(query, ref, account=None, run=None):
    """Link an item to an issue or pull request, to post as `account`, which must be the gh account. Without account,
    only checks and returns what a link would be. What the item holds now is not posted.
    Returns (key, ref, kind, login, linked)."""
    number = _ref(query)
    key = f'B{number}'
    repo, issue_number = parse_ref(ref)
    pinned = token(run)
    issue = gh('GET', f'repos/{repo}/issues/{issue_number}', run=run, token=pinned)
    if not isinstance(issue, dict) or issue.get('number') != issue_number:
        raise SyncError(f'GitHub has no issue or pull request {repo}#{issue_number}.')
    login = _login(run, pinned)
    kind = 'pr' if issue.get('pull_request') else 'issue'
    if account is not None and account.lower() != login.lower():
        raise invalid(f'gh is signed in as {login}, not {account}. Nothing was linked.')
    # The newest comment now: only later ones are pulled. IDs, not times: a comment in the link's second still counts.
    after = _newest_comment(repo, issue_number, issue.get('comments'), run, pinned) if account else 0
    with _sync_lock():
        data = load()
        block, _ = _block(number)
        if block is None:
            raise invalid(f'{key} is not in the backlog or DONE.md.')
        there = _link_of(block)
        if key in data and there == (data[key]['repo'], data[key]['number']):
            raise invalid(f'{key} is already linked to {data[key]["repo"]}#{data[key]["number"]}. Run github unlink first.')
        if there and there != (repo, issue_number):
            raise invalid(f'{key} already has a GitHub line for {there[0]}#{there[1]}. Remove it first.')
        if account is None:
            return key, f'{repo}#{issue_number}', kind, login, False
        finished = _finished(block)
        # The line goes first: without the state it syncs nothing, and a retry adopts it. A state entry whose line
        # never landed (a stop between the two) is replaced.
        if not there:
            _add_lines(number, [f'  - GitHub: {repo}#{issue_number}'])
        data[key] = {'repo': repo, 'number': issue_number, 'kind': kind, 'closed': finished, 'noted': '', 'login': login,
                     'sent': sorted({h for h, _ in _outgoing(block)} | ({_done_hash(number)} if finished else set())),
                     'seen': [], 'after': after, 'linked': str(issue.get('updated_at') or ''),
                     'since': str(issue.get('updated_at') or '')}
        _save(data)
    return key, f'{repo}#{issue_number}', kind, login, True


def unlink(query):
    """Stop syncing. The GitHub line goes, from the list or DONE.md; nothing on GitHub changes."""
    number = _ref(query)
    with _sync_lock():
        data = load()
        entry = data.pop(f'B{number}', None)

        def change(lines, at, end):
            lines[at + 1:end] = [line for line in lines[at + 1:end] if not LINK.fullmatch(line)]
        try:
            _edit(number, change)
        except ProjectError:
            pass  # the item is gone; the link still ends
        _save(data)
    if not entry:
        raise invalid(f'B{number} is not linked.')
    return f'{entry["repo"]}#{entry["number"]}'


def linked(query):
    """The link of an item, or None. Cheap: reads only github.json."""
    try:
        return load().get(f'B{_ref(query)}')
    except (SyncError, ProjectError):
        return None


def _newest_comment(repo, number, count, run, token):
    """The highest comment ID on the issue, from its last page: GitHub lists comments by ID, and the issue gives their
    count. Steps back while a page is empty (a comment deleted since the count), and reads on while pages are full
    (comments added since)."""
    page = max(1, -(-count // 100)) if isinstance(count, int) and count > 0 else 1

    def read(page):
        rows = gh('GET', f'repos/{repo}/issues/{number}/comments?per_page=100&page={page}', run=run, token=token)
        if not isinstance(rows, list):
            raise SyncError('GitHub gave comments that were not a list.')
        return rows, [row['id'] for row in rows if isinstance(row, dict) and isinstance(row.get('id'), int)]
    rows, ids = read(page)
    while not rows and page > 1:
        page -= 1
        rows, ids = read(page)
    newest = max([0] + ids)
    for _ in range(PAGES):
        if len(rows) < 100:
            return newest
        page += 1
        rows, ids = read(page)
        newest = max([newest] + ids)
    raise SyncError(f'{repo}#{number} got more than {PAGES * 100} comments while it was linked. Nothing was linked.')


def _comments(repo, number, since, run, token=None):
    """The comments written or edited since `since` (all, without it), oldest first. GitHub lists comments by ID, so a
    plain page cap would drop the newest; since keeps each read small. Refuses rather than read part of them."""
    query = f'&since={_earlier(since)}' if since else ''
    out = []
    for page in range(1, PAGES + 1):
        rows = gh('GET', f'repos/{repo}/issues/{number}/comments?per_page=100{query}&page={page}', run=run, token=token)
        if not isinstance(rows, list):
            raise SyncError('GitHub gave comments that were not a list.')
        out += [row for row in rows if isinstance(row, dict) and isinstance(row.get('id'), int)]
        if len(rows) < 100:
            return out
    raise SyncError(f'{repo}#{number} has more than {PAGES * 100} new comments. Nothing was synced.')


def _events(repo, number, run, token):
    """The issue's event pages, newest page first, each a list of events with IDs. The Link header of the first page
    names the last; long histories are read from the end, so only the newest pages are read."""
    path = f'repos/{repo}/issues/{number}/events?per_page=100&page='
    def read(page, include=False):
        rows, headers = gh('GET', path + str(page), run=run, token=token, include=True) if include else \
            (gh('GET', path + str(page), run=run, token=token), '')
        if not isinstance(rows, list):
            raise SyncError('GitHub gave issue events that were not a list.')
        return rows, headers
    first, headers = read(1, include=True)
    found = re.search(r'[?&]page=([0-9]+)>; rel="last"', headers)
    last = int(found[1]) if found else 1
    # The tail: the last page, and on while pages are full (events added since GitHub named the last page).
    tail, page = [first if last == 1 else read(last)[0]], last
    while len(tail[-1]) >= 100:
        if len(tail) > PAGES:
            raise SyncError(f'{repo}#{number} got more than {PAGES * 100} events while it was read. Nothing was synced.')
        page += 1
        tail.append(read(page)[0])
    pages = [*reversed(tail), *(first if n == 1 else None for n in range(last - 1, 0, -1))]
    for n, rows in zip([*range(page, last - 1, -1), *range(last - 1, 0, -1)], pages):
        if rows is None:
            rows = read(n)[0]
        yield [row for row in rows if isinstance(row, dict) and isinstance(row.get('id'), int)]


def _newest_event(repo, number, run, token):
    """The highest event ID of the issue, 0 when it has none."""
    for rows in _events(repo, number, run, token):
        if rows:
            return max(row['id'] for row in rows)
    return 0


def _closed_after(repo, number, mark, login, run, token):
    """Whether the issue has a close by login (the linked account) with an event ID above mark. Another person's close
    and reopen between the mark and the send is not ours. Reads back from the newest page to the mark."""
    for read, rows in enumerate(_events(repo, number, run, token), 1):
        if any(row.get('event') == 'closed' and row['id'] > mark
               and str((row.get('actor') or {}).get('login') or '').lower() == login.lower() for row in rows):
            return True
        if any(row['id'] <= mark for row in rows):
            return False
        if read >= PAGES:
            raise SyncError(f'{repo}#{number} has more than {PAGES * 100} events since the close. Nothing was synced.')
    return False


def _earlier(stamp):
    """GitHub's since, OVERLAP seconds before the newest change seen: since is whole seconds and strictly after."""
    try:
        moment = calendar.timegm(time.strptime(stamp, '%Y-%m-%dT%H:%M:%SZ')) - OVERLAP
    except (TypeError, ValueError, OverflowError):
        return stamp
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(moment))


def _pulled_line(comment):
    login = re.sub(r'[^A-Za-z0-9_\[\]-]', '', str((comment.get('user') or {}).get('login') or 'someone'))[:40]
    text = backlog._one_line(MARKER.sub('', str(comment.get('body') or '')))
    if len(text) > PULL_CHARS:
        text = text[:PULL_CHARS - 1] + '…'
    return f'  - GitHub @{login}: {text}' if text else None


def _done_hash(number):
    return _hash(f'done:B{number}')


def sync(query, *, dry_run=False, run=None):
    """Sync one linked item. Returns what happened, one line each. dry_run: read GitHub, change nothing anywhere,
    and say what would happen."""
    number = _ref(query)
    key, done_hash = f'B{number}', _done_hash(number)
    with _sync_lock():
        data = load()
        entry = data.get(key)
        if not entry:
            raise invalid(f'{key} is not linked. Run github link {key} owner/repo#34 first.')
        repo, issue_number, kind = entry['repo'], entry['number'], entry.get('kind', 'issue')
        block, in_list = _block(number)
        if block is None:
            raise invalid(f'{key} is not in the backlog or DONE.md.')
        if _link_of(block) != (repo, issue_number):
            raise invalid(f'{key} has no "GitHub: {repo}#{issue_number}" line. Run github unlink {key}, or put the line back.')
        sent, seen, closed = set(entry.get('sent', [])), set(entry.get('seen', [])), bool(entry.get('closed'))
        pinned = token(run)
        issue = gh('GET', f'repos/{repo}/issues/{issue_number}', run=run, token=pinned)
        if not isinstance(issue, dict):
            raise SyncError('GitHub gave an issue that was not an object.')
        login = _login(run, pinned)
        if login.lower() != str(entry.get('login') or '').lower():
            raise SyncError(f'{key} was linked to post as {entry.get("login") or "nobody"}, but gh is signed in as '
                            f'{login}. Nothing was synced. Sign in as {entry.get("login")}, or unlink and link again.')
        rows = _comments(repo, issue_number, entry.get('since'), run, pinned)
        since = max([str(entry.get('since') or '')] + [str(row.get('updated_at') or '') for row in rows]) or None

        # 1. Pull. Our own marked comments are only recorded: that recovers a sync that stopped between post and save.
        new_lines, skipped, report = [], 0, []
        for comment in rows:
            if comment['id'] in seen:
                continue
            seen.add(comment['id'])
            marked = MARKER.search(str(comment.get('body') or ''))
            if marked and (comment.get('user') or {}).get('login') == login:
                sent.add(marked[2])
                continue
            after = entry.get('after')
            if (comment['id'] <= after if isinstance(after, int)
                    else str(comment.get('created_at') or '') <= str(entry.get('linked') or '')):
                continue  # written before the link, or edited since: not part of the sync
            if comment.get('author_association') not in TRUSTED:
                skipped += 1
                continue
            line = _pulled_line(comment)
            if line:
                new_lines.append(line)

        # A close that gh did not confirm: it landed if the events hold a close newer than the last event before it
        # was sent (a reopen since then stands). Event IDs, not times: a close and reopen in that same second is older.
        # Otherwise it did not land, and it is sent again below.
        state = issue.get('state')
        if entry.get('closing') is not None:
            mark = entry['closing'] if isinstance(entry['closing'], int) else 0
            closed = state == 'closed' or _closed_after(repo, issue_number, mark, entry['login'], run, pinned)
            if not dry_run:
                del entry['closing']

        # 2. Done state. An item opened again here gets a new comment and close when it is ticked again. A done that
        # came from GitHub (step 5) sends nothing back, even if the sync stopped before it saved.
        finished = _finished(block)
        if not finished:
            sent.discard(done_hash)
            closed = False
        elif re.fullmatch(rf'GitHub (?:issue closed|issue closed as not planned|pull request merged): '
                          rf'{re.escape(repo)}#{issue_number}', _done_result(block)):
            sent.add(done_hash)
            closed = True

        # 3. What to post: the notes not sent yet, then a finished item's result. All scrubbed before any post.
        posts = []
        for hashed, text in _outgoing(block):
            if hashed not in sent and hashed not in {h for h, _ in posts}:
                try:
                    posts.append((hashed, scrub(text)))
                except SyncError as exc:
                    raise SyncError(f'{key}: {exc} The line: {text[:80]}') from None
        if finished and done_hash not in sent:
            posts.append((done_hash, f'Done: {scrub(_done_result(block))}'))
        reason = issue.get('state_reason')
        close = finished and kind == 'issue' and state == 'open' and not closed
        merged = bool((issue.get('pull_request') or {}).get('merged_at'))
        noted = f'{state}:{reason}:{merged}'
        change = not finished and in_list and state == 'closed' and noted != entry.get('noted')
        if kind == 'pr':
            what, done = ('pull request merged', True) if merged else ('pull request closed without a merge', False)
        else:
            what, done = ('issue closed as not planned' if reason == 'not_planned' else 'issue closed'), True
        if dry_run:
            report += [f'Would pull: {line.strip()}' for line in new_lines]
            report += [f'Would post to {repo}#{issue_number} as {login}: {body}' for _, body in posts]
            if close:
                report.append(f'Would close {repo}#{issue_number} as completed.')
            if skipped:
                report.append(f'Would skip {skipped} comment(s) from people outside the repository.')
            if change:
                report.append(f'Would tick {key}: {what} on GitHub.' if done else f'Would note: {what}; {key} stays open.')
            return report or ['Nothing to sync.']

        def save():
            entry.update(sent=sorted(sent), seen=sorted(seen), closed=closed, since=since)
            data[key] = entry
            _save(data)

        # 4. Pulled lines land first, so a failed post never loses a comment already recorded as seen.
        if new_lines:
            _add_lines(number, new_lines)
            report += [f'Pulled: {line.strip()}' for line in new_lines]
        if skipped:
            report.append(f'Skipped {skipped} comment(s) from people outside the repository.')
        if state == 'open':
            entry['noted'] = noted  # a later close counts again
        save()

        # 5. Push, saving after each post.
        for hashed, body in posts:
            marker = f'<!-- tether-backlog {key} {hashed} -->'
            made = gh('POST', f'repos/{repo}/issues/{issue_number}/comments', {'body': f'{body}\n\n{marker}'}, run=run,
                      token=pinned)
            if isinstance(made, dict) and isinstance(made.get('id'), int):
                seen.add(made['id'])
            sent.add(hashed)
            save()
            report.append(f'Posted: {body}')
        if close:
            # Pending until gh confirms it. Any failure leaves it pending: a timeout or a 502 may have closed it, and
            # the next sync reads the events to tell. Never sent twice for one done, and never left recorded as closed
            # when it did not land.
            mark = _newest_event(repo, issue_number, run, pinned)
            closed, entry['closing'] = True, mark
            save()
            gh('PATCH', f'repos/{repo}/issues/{issue_number}', {'state': 'closed', 'state_reason': 'completed'},
               run=run, token=pinned)
            del entry['closing']
            save()
            report.append(f'Closed {repo}#{issue_number}.')

        # 6. GitHub's state, read before the push. Recorded only once acted on, so a failed tick is tried again.
        if change:
            if done:
                try:
                    backlog.mark_done(key, result=f'GitHub {what}: {repo}#{issue_number}', who='GitHub')
                except ProjectError as exc:
                    report.append(f'{key} not ticked: {exc}')
                    return report
                sent.add(done_hash)  # GitHub closed it: no Done comment goes back
                closed = True
                report.append(f'Done: {key}, {what} on GitHub.')
            else:
                _add_lines(number, [f'  - GitHub: {repo}#{issue_number} {what}; the item stays open.'])
                report.append(f'Noted: {what}; {key} stays open.')
            entry['noted'] = noted
            save()
        return report or ['Nothing to sync.']


def sync_all(*, dry_run=False, run=None):
    """Sync every linked item. Returns {ref: lines or error}."""
    out = {}
    for key in sorted(load(), key=lambda k: int(k[1:])):
        try:
            out[key] = sync(key, dry_run=dry_run, run=run)
        except (SyncError, ProjectError, OSError) as exc:
            out[key] = [f'Error: {exc}']
            if isinstance(exc, RateLimited):
                break  # the rest would be refused too, and retries count against the limit
    return out


def watch(stop=None, check=CHECK, poll=POLL):
    """The server's sync: a linked item that changed (in the browser too) within `check` seconds, every linked item
    every `poll` seconds. Errors are logged once each; a failed item is tried again at the next full pass."""
    stop = stop or threading.Event()
    marks, warned, last, pause, wait = {}, {}, None, 0.0, 0.0

    def mark(key):
        try:
            block, _ = _block(int(key[1:]))
        except (OSError, ValueError):
            return None
        return _hash('\n'.join(block or []))

    while not stop.wait(check):
        if time.monotonic() < pause:
            continue
        try:
            keys = list(load())
        except SyncError as exc:
            if warned.get('') != str(exc):
                audit._warn(f'GitHub sync: {exc}')
                warned[''] = str(exc)
            continue
        full = last is None or time.monotonic() - last >= poll
        if full:
            last = time.monotonic()
        for key in keys:
            before = mark(key)  # taken before the sync: a change made while it runs is seen at the next check
            if not full and marks.get(key) == before:
                continue
            try:
                sync(key)
            except RateLimited as exc:
                wait = min(max(wait * 2, poll, 60), 3600)  # GitHub: wait at least a minute, longer each time
                pause, last = time.monotonic() + wait, None
                audit._warn(f'GitHub sync paused for {int(wait)} s: {exc}')
                break
            except (SyncError, ProjectError, OSError) as exc:
                if warned.get(key) != str(exc):
                    audit._warn(f'GitHub sync of {key}: {exc}')
                    warned[key] = str(exc)
            else:
                warned.pop(key, None)
                wait = 0.0
            marks[key] = before

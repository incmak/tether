"""Check that Tether can answer Claude's permission and folder-trust cards after a version change (B1482).

Claude Code 2.1.346 wrote its card footers in lower case, and every approval and trust card went read-only in Tether
while the question canary still passed (B1485). This check runs the installed Claude in a private tmux server with a
throwaway HOME and a local fake Anthropic API: no account, no tokens, no network. It opens a Bash permission card and
a folder-trust card at 120 and 47 columns and requires Tether to read each one as actionable with Up, Down, Enter and
Escape. It never answers a card: it reads the screen, then kills its own tmux server and every process in it.

Rows: pass, refused (Tether read the card as read-only or as another control), or inconclusive (the card did not
appear, or the installed Claude is not the version under test). claude_canary.py adds the rows to its result, so a
refusal files the usual canary item.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

import paths
import procinfo
import task_process
import terminal_input

WIDTHS = (120, 47)
CARDS = ('permission', 'trust')
KEYS = ['Up', 'Down', 'Enter', 'Escape']
COMMAND = 'mkdir -p canary-out && true'
PROMPT = 'Run the canary command'
APPEAR = {'permission': re.compile(r'Do you want to proceed\?'), 'trust': re.compile(r'I trust this (?:folder|repository)')}
# Text that proves the card is the one this check asked for, not any other approval.
OWN = {'permission': ('Bash command', COMMAND), 'trust': ('Yes, I trust this', 'No, exit')}
OWN_ROW = {'permission': COMMAND, 'trust': 'No, exit'}  # one card row must be exactly this
TIMEOUT = 30


def keys():
    return [f'{card}-{width}' for card in CARDS for width in WIDTHS]


def empty():
    return {key: {'status': 'not run', 'reason': '', 'seconds': 0} for key in keys()}


class _Api(BaseHTTPRequestHandler):
    """The fake Anthropic API: the turn that carries PROMPT gets one Bash tool call; every other request plain text."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
        said = ' '.join(_text(message) for message in request.get('messages') or [] if message.get('role') == 'user')
        if request.get('tools') and PROMPT in said and not self.server.used:
            self.server.used = True
            block = {'type': 'tool_use', 'id': 'toolu_01Canary', 'name': 'Bash',
                     'input': {'command': COMMAND, 'description': 'Canary'}}
        else:
            block = {'type': 'text', 'text': 'ok'}
        body = _stream(block).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _text(message):
    content = message.get('content')
    if isinstance(content, str):
        return content
    return ' '.join(part.get('text', '') for part in content or [] if isinstance(part, dict))


def _stream(block):
    usage = {'input_tokens': 1, 'output_tokens': 1}
    tool = block['type'] == 'tool_use'
    start = dict(block, input={}) if tool else {'type': 'text', 'text': ''}
    delta = ({'type': 'input_json_delta', 'partial_json': json.dumps(block['input'])} if tool
             else {'type': 'text_delta', 'text': block['text']})
    events = [
        {'type': 'message_start', 'message': {'id': 'msg_canary', 'type': 'message', 'role': 'assistant',
                                              'model': 'claude-canary', 'content': [], 'stop_reason': None,
                                              'stop_sequence': None, 'usage': usage}},
        {'type': 'content_block_start', 'index': 0, 'content_block': start},
        {'type': 'content_block_delta', 'index': 0, 'delta': delta},
        {'type': 'content_block_stop', 'index': 0},
        {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use' if tool else 'end_turn', 'stop_sequence': None},
         'usage': usage},
        {'type': 'message_stop'},
    ]
    return ''.join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)


class _Tmux:
    def __init__(self, root, env, run):
        self.env, self.process_run = env, run
        self.pids, self.started = [], 0
        self.socket = None

    def __call__(self, *args, check=True):
        return self.process_run([paths.TMUX, '-L', self.socket, '-f', os.devnull, *args], env=self.env,
                                capture_output=True, text=True, timeout=5, check=check)

    def start(self, width, folder, binary):
        # A new socket for each card: the last card's server may still be exiting.
        self.started += 1
        self.socket = f'tether-screens-{os.getpid()}-{self.started}'
        started = self('new-session', '-d', '-s', 'canary', '-x', str(width), '-y', '45', '-c', str(folder),
                       '-P', '-F', '#{pane_pid}', binary, '--permission-mode', 'default', '--strict-mcp-config',
                       '--setting-sources', '', '--settings', '{"disableAllHooks":true}')
        pid = int(started.stdout.strip())
        self.pids.append(task_process.Process(pid, procinfo.start_ticks(pid)))

    def screen(self):
        return self('capture-pane', '-p', '-e', '-t', 'canary').stdout

    def stop(self):
        """Kill the session's processes, then the server. Every Claude here used a disposable HOME. The server is
        killed even when reading the process tree fails, so no private tmux server outlives the check."""
        processes = []
        try:
            pending = list(self.pids)
            while pending:
                parent = pending.pop()
                if not _alive(parent):
                    continue
                processes.append(parent)
                for pid in task_process.children(parent.pid):
                    try:
                        if procinfo.parent(pid) == parent.pid:
                            pending.append(task_process.Process(pid, procinfo.start_ticks(pid)))
                    except (FileNotFoundError, ProcessLookupError):
                        continue
            for process in processes:
                try:
                    os.kill(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        finally:
            self.pids = []
            if self.socket is not None:
                done = self('kill-server', check=False)
                if done.returncode and not re.search(r'no server running|error connecting to \S+ \(No such file or directory\)',
                                                     done.stderr or ''):
                    raise RuntimeError('Could not shut down the private tmux server.')
        deadline = time.monotonic() + 3
        while any(_alive(process) for process in processes):
            if time.monotonic() > deadline:
                raise RuntimeError('The screen canary still has running processes after shutdown.')
            time.sleep(0.05)


def _alive(process):
    try:
        fields = procinfo.stat_fields(process.pid)
        return fields[19] == process.ticks and fields[0] not in ('Z', 'X')
    except (FileNotFoundError, ProcessLookupError):
        return False


def installed(run=subprocess.run):
    """The installed Claude binary and its version, or (None, None)."""
    binary = shutil.which('claude')
    if not binary:
        return None, None
    output = run([binary, '--version'], capture_output=True, text=True, timeout=10).stdout.strip()
    match = re.fullmatch(r'(\d+\.\d+\.\d+)\s+\(Claude Code\)', output)
    return (binary, match[1]) if match else (binary, None)


def read(screen, folder):
    """What Tether makes of a card screen from a pane in folder: (kind, keys)."""
    def no_run(*args, **kwargs):
        raise RuntimeError('the screen canary reads only the captured screen')
    kind, binding = terminal_input.screen_key_prompt({'id': '%canary', 'agent': 'claude', 'thread': 'canary',
                                                      'cwd': str(folder)}, screen, no_run)
    return kind, (binding or {}).get('screenKeys')


def check(rows, version, directory, *, parent=None, run=subprocess.run, clock=time.monotonic, wait=time.sleep):
    """Fill `rows` (from empty()) for the installed Claude; save each captured card in `directory`. `version` is the
    version the canary was asked for; a refusal names the installed one.

    `parent` holds the throwaway folders. It must not be inside a git repository: the trust card then names the
    repository, and /tmp can hold a stray .git folder."""
    binary, found = installed(run)
    if found is None:
        for row in rows.values():
            row.update(status='inconclusive', reason='Could not identify the installed Claude Code version')
        return rows
    version = found  # like the question trial, check the installed Claude and name its version
    for row in rows.values():
        row['version'] = found
    root = sockets = api = tmux = None
    serving = False
    previous = _raise_on_term()
    try:
        root = Path(tempfile.mkdtemp(prefix='screens-', dir=parent))
        sockets = tempfile.mkdtemp(prefix='tsc-', dir='/tmp')  # a socket path must stay under 108 bytes
        api = ThreadingHTTPServer(('127.0.0.1', 0), _Api)
        api.used = False
        server = threading.Thread(target=api.serve_forever, daemon=True)
        server.start()
        serving = True
        env = {name: os.environ[name] for name in ('PATH', 'LANG', 'TERM') if name in os.environ}
        env.update(HOME=str(root / 'home'), USER='canary', SHELL='/bin/sh', TMUX_TMPDIR=sockets, TMPDIR=str(root),
                   DISABLE_AUTOUPDATER='1', CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',
                   ANTHROPIC_BASE_URL=f'http://127.0.0.1:{api.server_port}', ANTHROPIC_AUTH_TOKEN='canary-placeholder')
        tmux = _Tmux(root, env, run)
        (root / 'home').mkdir()
        for width in WIDTHS:
            for card in CARDS:
                _card(rows[f'{card}-{width}'], card, width, version, root, directory, tmux, api, binary, clock, wait)
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError, Terminated) as exc:
        for row in rows.values():
            if row['status'] == 'not run':
                row.update(status='inconclusive', reason=f'Screen check failed ({type(exc).__name__})')
        if isinstance(exc, Terminated):
            raise
    finally:
        try:
            if serving:
                api.shutdown()  # waits for serve_forever, so only once it runs
            if api is not None:
                api.server_close()
        finally:
            for folder in (root, sockets):
                if folder is not None:
                    shutil.rmtree(folder, ignore_errors=True)
            _restore_term(previous)
    return rows


def _card(row, card, width, version, root, directory, tmux, api, binary, clock, wait):
    started = clock()
    folder = root / f'{card}-{width}'
    folder.mkdir()
    trusted = {} if card == 'trust' else {str(folder): {'hasTrustDialogAccepted': True}}
    (root / 'home' / '.claude.json').write_text(json.dumps({
        'hasCompletedOnboarding': True, 'theme': 'dark', 'lastOnboardingVersion': version, 'projects': trusted}))
    api.used = False
    try:
        tmux.start(width, folder, binary)
        if card == 'permission':  # type only into the idle composer, never into a (partly drawn) startup card
            idle = _wait(tmux, lambda text: 'for shortcuts' in text and not re.search(r'trust|No, exit', text, re.I),
                         clock, wait)
            if idle is None:
                row.update(status='inconclusive', reason=f'Claude did not reach its idle prompt at {width} columns')
                return
            tmux('send-keys', '-t', 'canary', '-l', PROMPT)
            wait(0.4)
            tmux('send-keys', '-t', 'canary', 'Enter')
        screen = _wait(tmux, APPEAR[card].search, clock, wait)
        if screen is None:
            row.update(status='inconclusive', reason=f'The {card} card did not appear at {width} columns')
            return
        wait(0.5)  # let the card finish drawing
        screen = tmux.screen()
        name = f'screen-{card}-{width}.ansi'
        (directory / name).write_text(redact(screen, ((str(root), '~/work'), (str(paths.HOME), '~'))))
        plain = terminal_input.prompt_actions.plain(screen)
        kind, found_keys = read(screen, folder.resolve())
        own = card_text(plain)
        if (not all(part in ' '.join(own.split()) for part in OWN[card])
                or not any(re.sub(r'^[❯>\s]+', '', row).strip() == OWN_ROW[card] for row in own.splitlines())):
            row.update(status='inconclusive', reason=f'The {card} card at {width} columns is not the one this check '
                                                     'opened', capture=name)
        elif (kind, found_keys) == ('approval', KEYS):
            row.update(status='pass', reason='')
        else:
            footer = next((line.strip() for line in reversed(plain.splitlines()) if line.strip()), '')
            row.update(status='refused', capture=name, reason=(
                f'Tether reads the {card} card of Claude {version} at {width} columns as '
                f'{kind or "no card"} with keys {found_keys or []}; footer "{footer[:80]}"'))
    finally:
        try:
            tmux.stop()
        except BaseException:
            row.update(status='inconclusive', reason=f'Could not stop the private tmux server after the {card} card')
            raise
        finally:
            row['seconds'] = round(clock() - started, 1)


def card_text(plain):
    """The rows below the last rule: the card itself, not the conversation above it."""
    lines = plain.splitlines()
    rules = [at for at, line in enumerate(lines) if re.fullmatch(r'\s*─{3,}\s*', line)]
    return '\n'.join(lines[rules[-1] + 1:] if rules else [])


def redact(text, replacements):
    """Replace each private path, also where a style code or a wrap splits it."""
    between = r'(?:\x1b\[[0-9;]*m|\n[ \t│]*)*'
    for path, replacement in replacements:
        text = re.sub(between.join(map(re.escape, path)), replacement, text)
    return text


class Terminated(Exception):
    """SIGTERM arrived during the check: cleanup runs, then the caller sees it."""


def _raise_on_term():
    if threading.current_thread() is not threading.main_thread():
        return None

    def raise_terminated(_signum, _frame):
        raise Terminated('SIGTERM')
    return signal.signal(signal.SIGTERM, raise_terminated)


def _restore_term(previous):
    if previous is not None:
        signal.signal(signal.SIGTERM, previous)


def _wait(tmux, ready, clock, wait):
    deadline = clock() + TIMEOUT
    while clock() < deadline:
        screen = tmux.screen()
        if ready(terminal_input.prompt_actions.plain(screen)):
            return screen
        wait(0.5)
    return None


if __name__ == '__main__':
    import sys
    rows = empty()
    out = Path(sys.argv[2] if len(sys.argv) > 2 else tempfile.mkdtemp(prefix='screen-canary-'))
    out.mkdir(parents=True, exist_ok=True)
    print(json.dumps(check(rows, sys.argv[1], out), indent=1))

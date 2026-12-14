#!/usr/bin/env python3
"""Watch Claude Code, Codex and Antigravity CLI versions and verify Tether's terminal screens.

Subcommands:
  watch    Event-only tether watch script; persists version cursor in $TETHER_WATCH_STATE/versions.json
           and prints one line per agent update: `agent-update agent=<name> from=<old> to=<new>`.
  status   Compare installed CLI versions against the latest captured fixtures in server/fixtures/.
  capture  Capture redacted .txt and .ansi screen fixtures from a live or private_tmux pane.
  parsers  Run Tether's focused screen-parser unittest modules for one or all agents.
"""
import argparse
from contextlib import suppress
import getpass
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURES = ROOT / 'server' / 'fixtures'
VERSION_RE = re.compile(r'(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?)')
SAFE_PART = re.compile(r'^[A-Za-z0-9._-]{1,60}$')

AGENT_COMMANDS = {
    'claude': ['claude', '--version'],
    'codex': ['codex', '--version'],
    'antigravity': ['agy', '--version'],
}

PARSER_TESTS = {
    'claude': (
        'test_claude_screen_parsers',
        'test_claude_dialog',
        'test_claude_337_model_picker',
        'test_claude_model_window',
        'test_claude_shell_mode',
        'test_claude_working',
        'test_claude_21346_long_draft',
        'test_claude_canary',
        'test_claude_queue',
        'test_permissions_dialog',
        'test_elicitation_screens',
        'test_narrow_parsing',
        'test_wrapped_draft',
        'test_picker_choose',
        'test_cursor_pickers',
        'test_terminal_input',
        'test_screen_key_proof',
        'test_screen_write_inventory',
    ),
    'codex': (
        'test_codex_0177_draft',
        'test_codex_0177_frame',
        'test_codex_0177_model',
        'test_codex_canary',
        'test_codex_command_center',
        'test_codex_queue',
        'test_codex_trust_card',
        'test_codex_working',
        'test_codex_tasks',
        'test_narrow_parsing',
        'test_picker_choose',
        'test_terminal_input',
        'test_screen_key_proof',
    ),
    'antigravity': (
        'test_agy_chooser_keys',
        'test_agy_file_approval',
        'test_agy_mcp_approval',
        'test_agy_short_command',
        'test_agy_working',
        'test_antigravity_commands',
        'test_antigravity_models',
        'test_terminal_input',
        'test_screen_key_proof',
    ),
}


def parse_version(text):
    match = VERSION_RE.search(text or '')
    return match.group(1) if match else None


def version_key(text):
    if not text:
        return ()
    core = text.split('+', 1)[0]
    base, has_pre, pre = core.partition('-')
    try:
        nums = tuple(int(p) for p in base.split('.'))
    except ValueError:
        return ()
    return (*nums, 0 if has_pre else 1, pre)


def detect_version(agent, run=subprocess.run):
    cmd = AGENT_COMMANDS[agent]
    try:
        result = run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return parse_version(result.stdout) or parse_version(result.stderr)


def detect_versions(run=subprocess.run):
    return {agent: detect_version(agent, run=run) for agent in AGENT_COMMANDS}


def _write_json_atomic(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp)


def _read_state(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else None
    except (FileNotFoundError, ValueError, OSError):
        return None


def check_once(state_file, *, run=subprocess.run, emit_baseline=False):
    """Compare installed CLI versions against state_file, update state_file atomically, return event lines."""
    current = detect_versions(run=run)
    previous = _read_state(state_file)
    events = []
    if previous is None:
        if emit_baseline:
            for agent, version in current.items():
                if version:
                    events.append(f'agent-update agent={agent} from=none to={version}')
        _write_json_atomic(state_file, current)
        return events
    updated = dict(previous)
    changed = False
    for agent, version in current.items():
        if not version:
            continue
        old = previous.get(agent)
        if old != version:
            events.append(f'agent-update agent={agent} from={old or "none"} to={version}')
            updated[agent] = version
            changed = True
    if changed:
        _write_json_atomic(state_file, updated)
    return events


def _has_capture_content(entry):
    if entry.is_file():
        return entry.stat().st_size > 0
    if entry.is_dir():
        return any(child.is_file() and child.stat().st_size > 0 for child in entry.rglob('*'))
    return False


def fixture_versions(fixtures_dir=DEFAULT_FIXTURES):
    """Collect all captured fixture versions per agent in server/fixtures/ with real capture files."""
    found = {agent: set() for agent in AGENT_COMMANDS}
    if not fixtures_dir.is_dir():
        return {agent: [] for agent in AGENT_COMMANDS}
    for entry in fixtures_dir.iterdir():
        stem = entry.stem if entry.is_file() else entry.name
        for agent in AGENT_COMMANDS:
            match = re.match(rf'^{re.escape(agent)}_(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?)(?:_|$)', stem)
            if match and _has_capture_content(entry):
                found[agent].add(match.group(1))
    return {
        agent: sorted(versions, key=version_key)
        for agent, versions in found.items()
    }


def latest_fixture_versions(fixtures_dir=DEFAULT_FIXTURES):
    """Find the highest captured fixture version per agent in server/fixtures/."""
    return {
        agent: (versions[-1] if versions else None)
        for agent, versions in fixture_versions(fixtures_dir).items()
    }


def status_report(fixtures_dir=DEFAULT_FIXTURES, run=subprocess.run):
    installed = detect_versions(run=run)
    captured_all = fixture_versions(fixtures_dir)
    agents = {}
    for agent in AGENT_COMMANDS:
        inst = installed.get(agent)
        versions = captured_all.get(agent) or []
        cap = versions[-1] if versions else None
        has_exact = bool(inst and inst in versions)
        if not inst:
            state = 'not_installed'
        elif has_exact:
            state = 'up_to_date'
        elif not cap:
            state = 'needs_fixtures'
        elif version_key(inst) > version_key(cap):
            state = 'behind'
        else:
            state = 'missing_installed_version'
        agents[agent] = {
            'installed': inst,
            'latest_fixture': cap,
            'has_installed_fixture': has_exact,
            'state': state,
        }
    return {'fixtures_dir': str(fixtures_dir), 'agents': agents}


_HOME_PREFIX_RE = re.compile('/(?:' + 'home|Users' + ')/[A-Za-z0-9._-]+')
_ANSI_SEQ_RE = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))')


def _visible_map(text):
    """Return (plain_visible_text, index_map) where index_map[i] is the raw index of plain_visible_text[i]."""
    chars = []
    positions = []
    idx = 0
    length = len(text)
    while idx < length:
        if text[idx] == '\x1b':
            match = _ANSI_SEQ_RE.match(text, idx)
            if match:
                idx = match.end()
                continue
        chars.append(text[idx])
        positions.append(idx)
        idx += 1
    return ''.join(chars), positions


def _replace_visible_spans(text, patterns):
    """Replace regex matches on visible text even when ANSI escape sequences split the matched text."""
    visible, positions = _visible_map(text)
    if not visible:
        return text
    spans = []
    for regex, replacement in patterns:
        for match in regex.finditer(visible):
            if match.start() < match.end():
                spans.append((match.start(), match.end(), replacement))
    if not spans:
        return text
    # Prefer earlier starts and longer spans; drop overlapping sub-matches.
    spans.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    chosen = []
    cursor = 0
    for start, end, replacement in spans:
        if start < cursor:
            continue
        chosen.append((start, end, replacement))
        cursor = end
    out = []
    raw_cursor = 0
    for start, end, replacement in chosen:
        raw_start = positions[start]
        raw_end = positions[end - 1] + 1
        out.append(text[raw_cursor:raw_start])
        out.append(replacement)
        raw_cursor = raw_end
    out.append(text[raw_cursor:])
    return ''.join(out)


def scrub_text(text, *, home=None, user=None, extras=()):
    """Remove private paths and usernames before committing screen fixtures, including ANSI-styled text."""
    home_str = str(home if home is not None else Path.home()).rstrip('/')
    patterns = []
    if home_str and home_str != '/':
        patterns.append((re.compile(re.escape(home_str)), '/srv/user'))
    patterns.append((_HOME_PREFIX_RE, '/srv/user'))
    user_name = user if user is not None else getpass.getuser()
    if user_name and user_name not in ('user', 'root') and len(user_name) >= 3:
        patterns.append((re.compile(rf'(?<![A-Za-z0-9_]){re.escape(user_name)}(?![A-Za-z0-9_])'), 'user'))
    for extra in extras:
        if extra:
            patterns.append((re.compile(re.escape(extra)), '<redacted>'))
    return _replace_visible_spans(text, patterns)


def capture_pane(pane, *, agent, kind, name='frame', version=None, fixtures_dir=DEFAULT_FIXTURES,
                 socket=None, extra_redact=(), run=subprocess.run):
    if agent not in AGENT_COMMANDS:
        raise ValueError(f'Unknown agent: {agent}')
    if not SAFE_PART.fullmatch(kind) or not SAFE_PART.fullmatch(name):
        raise ValueError('Use letters, digits, dots, underscores or dashes for kind and name.')
    ver = version or detect_version(agent, run=run)
    if not ver or not SAFE_PART.fullmatch(ver):
        raise ValueError(f'Could not determine version for {agent}. Pass --version.')
    tmux_base = ['tmux'] + (['-S', socket] if socket else [])
    plain = run([*tmux_base, 'capture-pane', '-p', '-t', pane], capture_output=True, text=True, check=True, timeout=10)
    ansi = run([*tmux_base, 'capture-pane', '-p', '-e', '-t', pane], capture_output=True, text=True, check=True, timeout=10)
    out_dir = Path(fixtures_dir) / f'{agent}_{ver}_{kind}'
    out_dir.mkdir(parents=True, exist_ok=True)
    txt_path = out_dir / f'{name}.txt'
    ansi_path = out_dir / f'{name}.ansi'
    txt_path.write_text(scrub_text(plain.stdout, extras=extra_redact), encoding='utf-8')
    ansi_path.write_text(scrub_text(ansi.stdout, extras=extra_redact), encoding='utf-8')
    return txt_path, ansi_path


def parser_modules(agent, server_dir=ROOT / 'server'):
    agents = list(AGENT_COMMANDS) if agent == 'all' else [agent]
    seen = []
    for item in agents:
        for mod in PARSER_TESTS[item]:
            if mod not in seen and (Path(server_dir) / f'{mod}.py').is_file():
                seen.append(mod)
    return seen


def run_parsers(agent, server_dir=ROOT / 'server', run=subprocess.run):
    modules = parser_modules(agent, server_dir=server_dir)
    if not modules:
        return 1, []
    cmd = [sys.executable, '-m', 'unittest', *modules]
    result = run(cmd, cwd=str(server_dir))
    return result.returncode, modules


def cmd_watch(args):
    state_dir = args.state_dir or os.environ.get('TETHER_WATCH_STATE')
    if not state_dir:
        print('Set $TETHER_WATCH_STATE or pass --state-dir.', file=sys.stderr)
        return 2
    state_file = Path(state_dir) / 'versions.json'
    stop = threading.Event()

    def _stop(_signum, _frame):
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    while not stop.is_set():
        events = check_once(state_file, emit_baseline=args.emit_baseline)
        for line in events:
            print(line, flush=True)
        if args.once:
            break
        stop.wait(args.interval)
    return 0


def cmd_status(args):
    report = status_report(Path(args.fixtures))
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    print(f"Fixtures: {report['fixtures_dir']}")
    for agent, info in report['agents'].items():
        print(f"  {agent:12s} installed={info['installed'] or '-':10s} "
              f"latest_fixture={info['latest_fixture'] or '-':10s} state={info['state']}")
    return 0


def cmd_capture(args):
    try:
        txt_path, ansi_path = capture_pane(
            args.pane, agent=args.agent, kind=args.kind, name=args.name,
            version=args.version, fixtures_dir=Path(args.fixtures),
            socket=args.socket, extra_redact=args.redact or ())
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f'Capture failed: {exc}', file=sys.stderr)
        return 2
    print(f'Saved:\n  {txt_path}\n  {ansi_path}')
    return 0


def cmd_parsers(args):
    code, modules = run_parsers(args.agent)
    print(f'Ran {len(modules)} screen parser module(s) for {args.agent}.')
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    w = sub.add_parser('watch', help='poll installed agent CLIs and print one line per version change')
    w.add_argument('--interval', type=float, default=300.0, help='poll interval in seconds (default: 300)')
    w.add_argument('--once', action='store_true', help='check once and exit')
    w.add_argument('--state-dir', help='directory for versions.json (default: $TETHER_WATCH_STATE)')
    w.add_argument('--emit-baseline', action='store_true', help='emit update events on initial baseline creation')

    s = sub.add_parser('status', help='compare installed CLI versions against captured fixtures')
    s.add_argument('--fixtures', default=str(DEFAULT_FIXTURES))
    s.add_argument('--json', action='store_true')

    c = sub.add_parser('capture', help='capture redacted .txt and .ansi screen fixtures from a tmux pane')
    c.add_argument('--pane', required=True, help='tmux pane ID (e.g. %%12)')
    c.add_argument('--agent', required=True, choices=tuple(AGENT_COMMANDS))
    c.add_argument('--kind', required=True, help='fixture suffix, e.g. idle, approval, model_picker')
    c.add_argument('--name', default='frame', help='base filename inside fixture directory (default: frame)')
    c.add_argument('--version', help='override version (default: detected installed version)')
    c.add_argument('--fixtures', default=str(DEFAULT_FIXTURES))
    c.add_argument('--socket', help='optional private tmux socket path (-S)')
    c.add_argument('--redact', action='append', help='extra string to redact from captures')

    p = sub.add_parser('parsers', help='run Tether screen-parser unittest modules')
    p.add_argument('--agent', default='all', choices=('all', *AGENT_COMMANDS))

    args = parser.parse_args(argv)
    return {'watch': cmd_watch, 'status': cmd_status, 'capture': cmd_capture, 'parsers': cmd_parsers}[args.command](args)


if __name__ == '__main__':
    sys.exit(main())

"""Where Mobile Tmux finds its own files and each agent's files. Every location can be overridden with an environment variable."""
import os
from pathlib import Path
import shlex
import shutil
import sys


def _isolate_unittest_paths():
    """Install the test environment before any importer can capture a store path."""
    if 'unittest' not in sys.modules:
        return
    # The runner can import modules while loading tests or inside a running test.
    # Importing unittest by itself should leave ordinary tools and server imports alone.
    main_spec = getattr(sys.modules['__main__'], '__spec__', None)
    if getattr(main_spec, 'name', None) == 'unittest.__main__':
        from unittest_environment import isolate
        isolate()
        return
    runners = {'unittest.loader', 'unittest.case', 'unittest.suite', 'unittest.runner',
               'unittest.main', 'unittest.async_case'}
    frame = sys._getframe(1)
    while frame is not None:
        if frame.f_globals.get('__name__') in runners:
            from unittest_environment import isolate
            isolate()
            return
        frame = frame.f_back


_isolate_unittest_paths()


def _find_tmux():
    found = os.environ.get('MOBILE_TMUX_TMUX') or shutil.which('tmux')
    if found:
        return found
    import procinfo  # Only the fallback needs platform helpers; minimal CLI bundles omit them.
    if procinfo.DARWIN:
        for path in ('/opt/homebrew/bin/tmux', '/usr/local/bin/tmux'):
            if os.access(path, os.X_OK):
                return path
    return '/usr/bin/tmux'


HOME = Path(os.environ.get('MOBILE_TMUX_HOME') or Path.home())
CACHE = Path(os.environ.get('MOBILE_TMUX_CACHE') or HOME / '.cache/mobile-tmux')
SUBAGENTS_INDEX = Path(os.environ.get('TETHER_SUBAGENTS_INDEX') or CACHE / 'subagents-index.sqlite3')
# Small copies of pictures (file_thumbs.py). Files never opens this folder, so it has no override: one could close a shared folder.
FILE_THUMBS = CACHE / 'file-thumbs'
PARSERS = Path(os.environ.get('TETHER_PARSERS') or CACHE / 'parsers')
TETHER = Path(os.environ.get('TETHER_HOME') or HOME / '.tether')  # session projects (projects.py)
SHARE = Path(os.environ.get('TETHER_SHARE') or TETHER / 'share')
CONFIG = Path(os.environ.get('MOBILE_TMUX_CONFIG') or HOME / '.config/mobile-tmux')
# The calls feature owns this folder (0700) and its one file; no override, so it never takes over a shared folder.
CALLS_CONFIG = CONFIG / 'calls' / 'briskbot.json'
ATTENTION = Path(os.environ.get('TETHER_ATTENTION') or CACHE / 'attention.json')  # Attention mode asks (attention.py)
ASK_RESERVATIONS = Path(os.environ.get('TETHER_ASK_RESERVATIONS') or CONFIG / 'ask-reservations.json')
ENTERED_SENDS = Path(os.environ.get('TETHER_ENTERED_SENDS') or CONFIG / 'entered-sends.json')
URGENT_CALLS = Path(os.environ.get('TETHER_URGENT_CALLS') or CACHE / 'urgent-calls.json')  # urgent call planner (urgent_call.py)
URGENT_CALL_SETTINGS = Path(os.environ.get('TETHER_URGENT_CALL_SETTINGS') or CACHE / 'urgent-call-settings.json')
CALL_PIN = Path(os.environ.get('TETHER_CALL_PIN') or CACHE / 'call-pin.json')
LAYOUTS = Path(os.environ.get('TETHER_LAYOUTS') or CONFIG / 'layouts')  # custom layout JSON files (custom_layouts.py)
# The commit gate's log (commit_gate.py): one JSON line per checked commit.
COMMIT_GATE_LOG = Path(os.environ.get('TETHER_COMMIT_GATE_LOG') or HOME / '.cache/tether/commit-gate.log')
BACKGROUNDS = Path(os.environ.get('TETHER_BACKGROUNDS') or CONFIG / 'backgrounds')
TMUX = _find_tmux()


def _agent_python(executable=sys.executable, system='/usr/bin/python3'):
    """The interpreter that injected commands name. Agents run those commands as written, and Claude Code allow rules
    match the literal `/usr/bin/python3 <server dir>/agent_tab_cli.py start` (B959): sys.executable can be its target,
    /usr/bin/python3.12, which no rule matches. Another interpreter keeps sys.executable, so the command still runs."""
    try:
        return system if os.path.samefile(system, executable) else executable
    except OSError:
        return executable


# Agents run the Tether CLI commands that injected text gives them as written: name the interpreter and absolute path.
AGENT_PYTHON = os.environ.get('TETHER_AGENT_PYTHON') or _agent_python()


def agent_cli(name):
    """The command an agent runs for the Tether CLI script name, such as agent_tab_cli.py."""
    # Not a module-level Path: those are state stores, kept outside the account home (test_xplat_paths).
    return shlex.join((AGENT_PYTHON, str(Path(__file__).resolve().with_name(name))))


SYSTEMD_RUN = shutil.which('systemd-run')
# server.py sets this at start when it runs as a systemd service. Not read from the environment here: tmux panes
# started by the service inherit INVOCATION_ID too.
SCOPE_TMUX = False


def tmux_new_session():
    """The start of a `tmux new-session` command. When this runs as a systemd service (INVOCATION_ID is set) and no
    tmux server is up yet, new-session starts the server. It must not start inside this service's cgroup: a service
    restart kills every process there, and with it every user session (this happened on 2 Nov 2026). So the command
    runs in its own transient scope."""
    if SYSTEMD_RUN and SCOPE_TMUX:
        return [SYSTEMD_RUN, '--user', '--scope', '--quiet', '--collect', TMUX]
    return [TMUX]

CLAUDE = HOME / '.claude'
CLAUDE_JSON = HOME / '.claude.json'
CODEX = HOME / '.codex'
CODEX_HOOKS = Path(os.environ.get('MOBILE_TMUX_CODEX_HOOKS') or
                   Path(os.environ.get('CODEX_HOME') or CODEX) / 'hooks.json')
ANTIGRAVITY = HOME / '.gemini/antigravity-cli'


def acp_runtime():
    """The 0700 folder for Antigravity ACP host sockets (agy_acp_host.py). Short, because a socket path has 107 bytes."""
    override = os.environ.get('TETHER_ACP_RUNTIME')
    if override:
        return Path(override)
    runtime = os.environ.get('XDG_RUNTIME_DIR')
    return Path(runtime) / 'tether-acp' if runtime else CACHE / 'acp'


def claude_mcp_paths(cwd):
    config = Path(os.environ.get('CLAUDE_CONFIG_DIR') or CLAUDE)
    user = config / '.claude.json' if os.environ.get('CLAUDE_CONFIG_DIR') else CLAUDE_JSON
    return Path(os.environ.get('MOBILE_TMUX_CLAUDE_JSON') or user), config, cwd / '.mcp.json'


def codex_mcp_path():
    return Path(os.environ.get('CODEX_HOME') or CODEX) / 'config.toml'


def codex_plugin_cache():
    return Path(os.environ.get('CODEX_HOME') or CODEX) / 'plugins/cache'


def work():
    """The work board's project list (work_items.py). Read at call time: tests move TETHER."""
    return TETHER / 'work'


def reminders():
    """Reminders (reminders.py). Codex tabs get write access to this folder (project_launch.py)."""
    return Path(os.environ.get('TETHER_REMINDERS') or TETHER / 'reminders')


def friday_notes():
    """Topic notes shared by the server and the Friday worker."""
    return Path(os.environ.get('TETHER_FRIDAY_NOTES') or TETHER / 'friday-notes')


def friday_drafts():
    """Private fallback workspace for Friday's draft chats."""
    return Path(os.environ.get('TETHER_FRIDAY_DRAFTS') or TETHER / 'friday-drafts')


def friday_think():
    """Scratch workspaces for Friday's thinking chats."""
    return Path(os.environ.get('TETHER_FRIDAY_THINK') or TETHER / 'projects' / 'friday-think')


def friday_ask():
    """The private workspace for Friday's read-only Claude helper."""
    return Path(os.environ.get('TETHER_FRIDAY_ASK') or TETHER / 'projects' / 'friday-ask')


def shared_roots():
    """The data folders the Friday worker shares with the server. Compared at each Live start (friday_proxy)."""
    return {name: str(os.path.realpath(path)) for name, path in
            dict(notes=friday_notes(), tether=TETHER, config=CONFIG, cache=CACHE).items()}


def task_sources():
    """Settings and last complete Microsoft task snapshots (task_sources.py)."""
    return Path(os.environ.get('TETHER_TASK_SOURCES') or TETHER / 'task-sources')


def items():
    """Work items, by project prefix. Codex tabs get write access to this folder only (project_launch.py)."""
    return TETHER / 'items'


def private_file(name):
    """A file under the config folder (owner-only data such as the access token and push keys)."""
    return CONFIG / name


def agy_hooks():
    """Per-launch Antigravity hook folders (agy_hooks.py). Read at call time: tests move HOME."""
    return Path(os.environ.get('TETHER_AGY_HOOKS') or HOME / '.local/state/tether/agy-hooks')

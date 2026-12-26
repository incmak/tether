"""Claude Code in a direct tab (B1774): what agy_acp_host.py needs to run Claude over ACP instead of agy.

The ACP program is @agentclientprotocol/claude-agent-acp, a Node package on the official Agent SDK. Tether does not
ship it: a direct Claude tab is offered only where the package is installed (adapter()). It drives the user's own
installed Claude Code and its login.
"""

import json
import os
import re
import shutil
import signal
from pathlib import Path

import ask_bridge
import paths
import procinfo

ENTRY = 'node_modules/@agentclientprotocol/claude-agent-acp/dist/index.js'
NOT_INSTALLED = 'Direct Claude tabs need the claude-agent-acp package. It is not installed on this computer.'
NOT_TRUSTED = ('Claude does not trust {cwd}. Open the folder in a Claude terminal tab and trust it there first. '
               'Tether does not change folder trust.')
# Set by the Claude session that started this process, if any. A new session must not inherit them.
SESSION_ENV = ('CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_CODE_EXECPATH',
               'CLAUDE_CODE_SSE_PORT')
# The adapter announces turns that Claude starts by itself, and background work, only to a client that declares this.
CLIENT_META = {'jetbrains': {'air': {'version': 1, 'capabilities': ['asyncTasks']}}}
MODEL_ID = re.compile(r'claude-([a-z]+)-(\d+(?:-\d{1,2})?)(?:-\d{8})?')
FULL_AUTO_MODE = 'bypassPermissions'
# The adapter's mode ids and the names Tether uses for the same modes of a terminal tab (footer.MODE_LABELS).
MODE_KEYS = {'acceptEdits': 'accept', 'bypassPermissions': 'bypass'}
MODE_IDS = {key: mode for mode, key in MODE_KEYS.items()}


def adapter():
    """The adapter's entry file, or None. TETHER_CLAUDE_ACP names the folder it was installed in."""
    folder = Path(os.environ.get('TETHER_CLAUDE_ACP') or paths.TETHER / 'claude-acp')
    entry = folder / ENTRY
    return entry if entry.is_file() else None


def available():
    return bool(adapter() and shutil.which('node') and shutil.which('claude'))


def refusal():
    """Why this computer cannot run a direct Claude tab, or ''."""
    return '' if available() else NOT_INSTALLED


def argv():
    """The command of the ACP program, or None when a part is missing."""
    entry, node = adapter(), shutil.which('node')
    return [node, str(entry)] if entry and node and shutil.which('claude') else None


def offered_model(options, model):
    """The adapter's value for a full model id. It lists the newest model of a family by alias only: "haiku" is
    named "Haiku 5.5", and claude-haiku-5-5 is not a value. Returns model unchanged when no single name matches."""
    found = MODEL_ID.fullmatch(model)
    choices = next((o.get('options') for o in options if isinstance(o, dict) and o.get('id') == 'model'), None)
    choices = [c for c in choices or () if isinstance(c, dict)]
    if not found or any(c.get('value') == model for c in choices):
        return model
    name = f'{found[1]} {found[2].replace("-", ".")}'
    values = [c.get('value') for c in choices if str(c.get('name')).lower() == name]
    return values[0] if len(values) == 1 else model


def is_claude(pid):
    """True when pid runs the installed Claude Code. Its process name is the version number, not "claude"."""
    try:
        exe = Path(os.readlink(f'{procinfo.ROOT}/{pid}/exe'))
    except OSError:
        return False
    return exe.name == 'claude' or exe.parent.name == 'versions'


def session_record(pid):
    """Claude's own record of a running session (~/.claude/sessions/PID.json), or {}."""
    try:
        data = json.loads((paths.CLAUDE / 'sessions' / f'{pid}.json').read_text())
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) and data.get('pid') == pid else {}


def env():
    values = {key: value for key, value in os.environ.items() if key not in SESSION_ENV}
    values['CLAUDE_CODE_EXECUTABLE'] = os.path.realpath(shutil.which('claude') or 'claude')
    values['CLAUDE_AGENT_ACP_PROTOCOL'] = 'v1'
    values[ask_bridge.DIRECT_ENV] = '1'
    return values


def trusted(cwd, settings=None):
    """True when Claude's own record trusts the folder or a folder above it.

    The adapter starts Claude without its trust question and applies the folder's settings and hooks, so Tether asks
    here. The home folder is refused: Claude never records trust for it. Fails closed on any read or parse error.
    """
    folder = Path(os.path.realpath(cwd))
    if folder in {paths.HOME.resolve(), Path.home().resolve()}:
        return False
    try:
        data = json.loads(Path(settings or paths.claude_mcp_paths(folder)[0]).read_text())
    except (OSError, ValueError, RecursionError):
        return False
    projects = data.get('projects') if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        return False
    return any(isinstance(entry := projects.get(str(path)), dict) and entry.get('hasTrustDialogAccepted') is True
               for path in (folder, *folder.parents))


def session_meta():
    """The settings that tether-claude gives a terminal tab (project hook, folders, advisor), for session/new.

    The adapter asks for prompt suggestions by default. Tether does not show them, and each one is an extra model
    request, so they are off (B1788). A project failure leaves its settings out: as in project_launch.launch, a broken
    project never stops a tab."""
    options = {'promptSuggestions': False}
    try:
        import project_launch
        pid = project_launch.current_project()
        args = (project_launch.claude_args(pid, [], project_launch.current_group()) if pid
                else project_launch.claude_plain_args([]))
        settings = json.loads(args[args.index('--settings') + 1]) if '--settings' in args else {}
    except Exception:  # noqa: BLE001
        settings = {}
    if settings:
        options['settings'] = settings
    return {'claudeCode': {'options': options}}


# Claude runs each command in a process session of its own, so a kill of Claude's group does not reach it --------------
def _stat(pid):
    """(parent, start time) of a process, or None."""
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return int(fields[1]), fields[19]
    except (OSError, ValueError, IndexError):
        return None


def commands_below(root):
    """{pid: start time} of every process below root. A process that a command detached (its shell has ended) belongs
    to the host by then, not to root: it is not listed, and it outlives the tab as it does in a terminal tab."""
    table = {int(name): info for name in os.listdir('/proc') if name.isdigit() and (info := _stat(name))}
    children = {}
    for pid, (parent, _start) in table.items():
        children.setdefault(parent, []).append(pid)
    found, stack = {}, [root]
    while stack:
        for pid in children.get(stack.pop(), ()):
            if pid not in found:
                found[pid] = table[pid][1]
                stack.append(pid)
    return found


def kill_commands(commands):
    """SIGKILL each listed process that is still the same one, with its group when it leads one."""
    for pid, start in commands.items():
        info = _stat(pid)
        if info is None or info[1] != start:
            continue
        try:
            (os.killpg if os.getpgid(pid) == pid else os.kill)(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

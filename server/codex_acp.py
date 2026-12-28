"""Codex in a direct tab (B1822): what agy_acp_host.py needs to run Codex over ACP instead of agy.

The ACP program is @agentclientprotocol/codex-acp, a Node package that drives `codex app-server`. Tether does not ship
it: a direct Codex tab is offered only where the package is installed (adapter()). It runs the user's own installed
Codex and its login. See claude_acp.py for the Claude side.
"""

import json
import os
import shutil
import tomllib
from pathlib import Path

import claude_acp
import paths

ENTRY = 'node_modules/@agentclientprotocol/codex-acp/dist/index.js'
NOT_INSTALLED = 'Direct Codex tabs need the codex-acp package. It is not installed on this computer.'
NOT_TRUSTED = ('Codex does not trust {cwd}. Open the folder in a Codex terminal tab and trust it there first. '
               'Tether does not change folder trust.')
PLAN_ONLY = 'Direct Codex tabs run on the ChatGPT plan only. Use a terminal tab for another Codex provider.'
# Commands of the Codex terminal screen that the adapter does not have. It would send them to the model as text.
TERMINAL_COMMANDS = frozenset(('/ps', '/stop', '/new', '/clear', '/resume', '/fork', '/model', '/permissions', '/approvals',
                               '/fast', '/diff', '/agent', '/theme', '/quit', '/exit'))
TERMINAL_COMMAND_REFUSED = ('{command} needs the Codex terminal screen, and this tab uses a direct connection. '
                            'To use it, choose Switch to terminal in the tab menu.')
# The adapter keeps Plan mode apart from the permission mode. Tether shows both as one mode, as in a Claude tab.
PLAN_CONFIG = 'collaboration_mode'
IN_PLAN_MODE = 'This chat is in Plan mode. Choose another mode in this tab, then switch it to the terminal.'
# Set by the agent session that started this process, if any. A new session must not inherit them.
SESSION_ENV = (*claude_acp.SESSION_ENV, 'CODEX_THREAD_ID', 'CODEX_CI', 'CODEX_SANDBOX', 'CODEX_SANDBOX_NETWORK_DISABLED')
# The adapter's modes as `codex` flags, for a tab that goes back to the terminal.
MODE_FLAGS = {
    'read-only': ('-s', 'read-only', '-a', 'on-request', '-c', 'approvals_reviewer="user"'),
    'workspace-write': ('-s', 'workspace-write', '-a', 'on-request', '-c', 'approvals_reviewer="user"'),
    'agent': ('-s', 'workspace-write', '-a', 'on-request', '-c', 'approvals_reviewer="auto_review"'),
    'agent-full-access': ('-s', 'danger-full-access', '-a', 'never'),
}


def adapter():
    """The adapter's entry file, or None. TETHER_CODEX_ACP names the folder it was installed in."""
    folder = Path(os.environ.get('TETHER_CODEX_ACP') or paths.TETHER / 'codex-acp')
    entry = folder / ENTRY
    return entry if entry.is_file() else None


def refusal():
    """Why this computer cannot run a direct Codex tab, or ''."""
    return '' if adapter() and shutil.which('node') and shutil.which('codex') else NOT_INSTALLED


def argv():
    """The command of the ACP program, or None when a part is missing."""
    return None if refusal() else [shutil.which('node'), str(adapter())]


def _config():
    """The user's Codex config, or None when it cannot be read."""
    import codex_trust
    from project_launch import _toml
    return _toml(codex_trust.home() / 'config.toml')


def trusted(cwd):
    """True when Codex's own config trusts the folder or its repository. Fails closed.

    The adapter treats a folder without a record as trusted, so Tether asks here."""
    import codex_trust
    config = _config()
    known = config.get('projects') if isinstance(config, dict) else None
    if not isinstance(known, dict):
        return False
    entry = known.get(codex_trust.target_key(os.path.realpath(cwd), config))
    return isinstance(entry, dict) and entry.get('trust_level') == 'trusted'


def _launch_config(args):
    """tether-codex arguments (`-c key=toml`, `--add-dir DIR`) as the adapter's CODEX_CONFIG."""
    config, folders, rest = {}, [], iter(args)
    for arg in rest:
        if arg == '-c':
            key, _, raw = next(rest).partition('=')
            try:
                config[key.strip()] = tomllib.loads('value = ' + raw)['value']
            except tomllib.TOMLDecodeError:
                config[key.strip()] = raw  # Codex also takes a value that is not TOML as text
        elif arg == '--add-dir':
            folders.append(next(rest))
        else:
            raise ValueError(f'Unexpected Codex argument {arg}.')
    if folders:
        saved = ((_config() or {}).get('sandbox_workspace_write') or {}).get('writable_roots') or []
        config['sandbox_workspace_write.writable_roots'] = [*saved, *folders]
    return config


def _mode_of(config):
    """The adapter's mode for Codex settings, or a stricter one where no mode matches them."""
    policy, reviewer = config.get('approval_policy'), config.get('approvals_reviewer')
    profile = config.get('default_permissions')  # Codex uses it before sandbox_mode
    sandbox = config.get('sandbox_mode') or 'workspace-write'
    if profile is not None:
        sandbox = {':workspace': 'workspace-write', ':danger-full-access': 'danger-full-access'}.get(
            profile if isinstance(profile, str) else '')
    if (config.get('profile') is not None or policy not in (None, 'on-request', 'never')
            or sandbox not in ('workspace-write', 'danger-full-access')):
        return 'read-only'
    if sandbox == 'danger-full-access':
        return 'agent-full-access' if policy == 'never' else 'workspace-write'
    return 'agent' if reviewer == 'auto_review' and policy in (None, 'on-request') else 'workspace-write'


def start_mode(launch, cwd):
    """The mode of a new chat: what the user's Codex settings give a terminal tab, never a looser one.

    A project's own .codex/config.toml can only make it stricter here."""
    import codex_trust
    from project_launch import _managed, _toml
    user = _config()
    if user is None or _managed():  # settings that Tether cannot read
        return 'read-only'
    modes, layers, home = [_mode_of({**user, **launch})], {}, os.path.realpath(codex_trust.home())
    for folder in reversed((Path(cwd), *Path(cwd).parents)):
        if os.path.realpath(folder / '.codex') != home:
            layer = _toml(folder / '.codex/config.toml')
            if layer is None:
                return 'read-only'
            layers.update(layer)
    if layers:
        modes.append(_mode_of({**user, **layers, **launch}))
    return min(modes, key=list(MODE_FLAGS).index)


def env(pane, cwd, resume=False):
    """The adapter's environment, with the settings that tether-codex gives a terminal tab.

    A project failure leaves its settings out: as in project_launch.launch, a broken project never stops a tab."""
    import project_launch
    values = {key: value for key, value in os.environ.items() if key not in SESSION_ENV}
    try:
        pid = project_launch.current_project()
        config = _launch_config(project_launch.codex_args(pid, [], project_launch.current_group() if pid else None))
    except Exception:  # noqa: BLE001
        config = {}
    # Tether's commands in the tab find their own tab by this variable. Codex can drop it from a command's environment.
    config['shell_environment_policy.set.TMUX_PANE'] = pane
    values.update(CODEX_PATH=shutil.which('codex') or 'codex', CODEX_CONFIG=json.dumps(config), NO_BROWSER='1',
                  **{project_launch.GUARD: '1'})
    if not resume:  # without a mode the adapter lets a model review approvals; a saved chat keeps its own mode
        values['INITIAL_AGENT_MODE'] = start_mode(config, cwd)
    return values


def last_turn(transcript):
    """(model, effort, mode id) of the last turn in a Codex rollout. The mode is None when it has no direct
    counterpart (a permission profile, an approval policy such as never) or the chat is in Plan mode."""
    import codex_trust
    turn = codex_trust.last_turn_context(transcript)
    if not turn:
        return None, None, None
    sandbox, plan = turn.get('sandbox_policy'), turn.get('collaboration_mode')
    sandbox = sandbox.get('type') if isinstance(sandbox, dict) else None
    plan = plan.get('mode') if isinstance(plan, dict) else plan
    approval, reviewer = turn.get('approval_policy'), turn.get('approvals_reviewer') or 'user'
    mode = None
    if plan != 'plan' and reviewer in ('user', 'auto_review'):
        # A direct read-only tab asks the user, which is never looser than a model that reviews.
        if sandbox == 'read-only' and approval == 'on-request':
            mode = 'read-only'
        elif sandbox == 'workspace-write' and approval == 'on-request':
            mode = 'agent' if reviewer == 'auto_review' else 'workspace-write'
        elif sandbox == 'danger-full-access' and approval == 'never':
            mode = 'agent-full-access'
    return turn.get('model'), turn.get('effort'), mode

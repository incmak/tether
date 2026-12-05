"""Positive identification of configured stdio MCP launches for Sleep."""
from dataclasses import dataclass
from itertools import islice
import json
import os
from pathlib import Path
import re
import shutil
import tomllib

import paths
import procinfo
from sleep_files import read_small


def _object(value):
    if not isinstance(value, dict):
        raise ValueError('Expected an MCP configuration object.')
    return value


def _read(path, watch, parse=json.loads):
    watch(path)
    try:
        return _object(parse(read_small(path, 1024 * 1024).decode()))
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        raise ValueError(f'Cannot read MCP configuration in {path.name}.') from exc


def _servers(records, *, disabled=(), plugin=None):
    for name, raw in _object(records).items():
        if name in disabled:
            continue
        server = _object(raw)
        if (server.get('enabled') is False or server.get('type', 'stdio') != 'stdio'
                or 'url' in server):
            continue
        command, args = server.get('command'), server.get('args', [])
        if (not isinstance(command, str) or not command or not isinstance(args, list)
                or not all(isinstance(arg, str) for arg in args)):
            raise ValueError('Invalid MCP stdio command or arguments.')
        argv = (command, *args)
        if plugin is not None:
            argv = tuple(arg.replace('${CLAUDE_PLUGIN_ROOT}', str(plugin)) for arg in argv)
        yield argv, server


def _settings(cwd, config, watch):
    return [_read(file, watch) for file in (
        config / 'settings.json', cwd / '.claude/settings.json', cwd / '.claude/settings.local.json')]


def _names(sources, key):
    names = set()
    for source in sources:
        values = source.get(key, [])
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ValueError(f'Invalid Claude MCP setting {key}.')
        names.update(values)
    return names


def _claude_plugins(cwd, config, settings, disabled, watch):
    enabled = {}
    for source in settings:
        enabled.update(_object(source.get('enabledPlugins', {})))
    if not any(value is True for value in enabled.values()):
        return
    plugins = config / 'plugins'
    index = _object(_read(plugins / 'installed_plugins.json', watch).get('plugins', {}))
    cache = (plugins / 'cache').resolve()
    for name, active in enabled.items():
        if active is not True:
            continue
        installations = index.get(name, [])
        if not isinstance(installations, list):
            raise ValueError('Invalid Claude plugin installation list.')
        candidates = {}
        for record in installations:
            raw = _object(record)
            scope = raw.get('scope')
            if scope == 'user' or (scope in ('project', 'local') and raw.get('projectPath') == str(cwd)):
                root = Path(raw['installPath']).resolve()
                if root.is_relative_to(cache):
                    candidates[scope] = root
        root = next((candidates[scope] for scope in ('local', 'project', 'user') if scope in candidates), None)
        if root is None:
            continue
        standalone = _read(_inside(root / '.mcp.json', root, watch), watch)
        manifest = _read(_inside(root / '.claude-plugin/plugin.json', root, watch), watch)
        declarations = manifest.get('mcpServers', {})
        merged = dict(_object(standalone.get('mcpServers', standalone)))
        for item in declarations if isinstance(declarations, list) else [declarations]:
            if isinstance(item, str):
                file = _inside(root / item, root, watch)
                servers = _read(file, watch)
                merged.update(_object(servers.get('mcpServers', servers)))
            else:
                merged.update(_object(item))
        plugin_name = name.split('@', 1)[0]
        servers = {key: raw for key, raw in merged.items() if f'plugin:{plugin_name}:{key}' not in disabled}
        for argv, _ in _servers(servers, disabled=disabled, plugin=root):
            yield Launch(argv, cwd)


@dataclass(frozen=True)
class Launch:
    argv: tuple
    cwd: Path


def _inside(path, root, watch):
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError('MCP plugin path leaves its installed cache.')
    watch(path)
    return resolved


def _directories(path, cache, watch):
    path = _inside(path, cache, watch)
    try:
        with os.scandir(path) as entries:
            for index, entry in enumerate(islice(entries, 4097)):
                if index == 4096:
                    raise ValueError('Too many entries in the MCP plugin cache.')
                if entry.is_dir(follow_symlinks=False):
                    yield Path(entry.path)
    except FileNotFoundError:
        return


def _codex_plugins(config, fallback_cwd, watch):
    cache = paths.codex_plugin_cache().absolute()
    watch(cache)
    cache = cache.resolve()
    plugins = _object(config.get('plugins', {}))
    for marketplace in _directories(cache, cache, watch):
        for plugin in _directories(marketplace, cache, watch):
            if _object(plugins.get(f'{plugin.name}@{marketplace.name}', {})).get('enabled') is False:
                continue
            for version in _directories(plugin, cache, watch):
                root = _inside(version, cache, watch)
                source = _read(_inside(root / '.mcp.json', cache, watch), watch)
                for argv, server in _servers(source.get('mcpServers', source)):
                    if server.get('environment_id', 'local') != 'local':
                        continue
                    path = _codex_cwd(server, root)
                    yield Launch(argv, _inside(path, cache, watch) if path is not None else fallback_cwd)


def _codex_cwd(server, base):
    value = server.get('cwd')
    if value is None:
        return None
    if not isinstance(value, str) or not value or '\0' in value:
        raise ValueError('Invalid Codex MCP working directory.')
    return base / value


def configured(agent, cwd, watch, *, thread_cwd=None):
    cwd = cwd.resolve(strict=True)
    if agent == 'codex':
        config = _read(paths.codex_mcp_path(), watch, tomllib.loads)
        fallback_cwd = Path(thread_cwd).resolve() if thread_cwd else cwd
        launches = set(_codex_plugins(config, fallback_cwd, watch))
        for argv, server in _servers(config.get('mcp_servers', {})):
            if server.get('environment_id', 'local') != 'local':
                continue
            # The local rmcp launcher passes an explicit cwd directly to spawn.
            # An omitted cwd uses the local thread runtime directory.
            path = _codex_cwd(server, cwd)
            if path is not None:
                watch(path)
            launches.add(Launch(argv, path.resolve() if path is not None else fallback_cwd))
        return frozenset(launches)
    user_file, config, project_file = paths.claude_mcp_paths(cwd)
    user = _read(user_file, watch)
    project = _object(_object(user.get('projects', {})).get(str(cwd), {}))
    settings = _settings(cwd, config, watch)
    approval = (project, *settings)
    # A repository can ship its own settings. Only persisted trust lets project files grant approval.
    trusted = project.get('hasTrustDialogAccepted') is True
    local_home = cwd == paths.HOME.resolve() or cwd / '.claude' == config
    grants = (project, settings[0], *settings[1:]) if trusted else (project, settings[0])
    if not trusted and local_home:
        grants = (*grants, settings[2])
    approved = _names(grants, 'enabledMcpjsonServers')
    rejected = _names(approval, 'disabledMcpjsonServers')
    approve_all = next((source['enableAllProjectMcpServers'] is True for source in reversed(grants)
                        if 'enableAllProjectMcpServers' in source), False)
    disabled = _names((user, *approval), 'disabledMcpServers')
    local = _read(project_file, watch)
    declared = dict(_object(user.get('mcpServers', {})))
    declared.update({name: server for name, server in _object(local.get('mcpServers', {})).items()
                     if name not in rejected and (approve_all or name in approved)})
    declared.update(_object(project.get('mcpServers', {})))
    # Claude's normal CLI inherits its process cwd for all stdio declaration scopes.
    launches = (Launch(argv, cwd) for argv, _ in _servers(declared, disabled=disabled))
    return frozenset((*launches, *_claude_plugins(cwd, config, settings, disabled, watch)))


# Only these npm package-to-binary mappings have a captured launcher chain.
NPM_BINS = {('@playwright/mcp@latest',): 'playwright-mcp', ('shadcn@latest', 'mcp'): 'shadcn'}


def npm_launch(configured_argv):
    command, *args = configured_argv
    if command == 'npm' and args[:1] == ['exec']:
        args = args[1:]
    elif command != 'npx':
        return None
    if args[:1] in (['-y'], ['--yes']):
        args = args[1:]
    args = tuple(args)
    return (args, NPM_BINS[args]) if args in NPM_BINS else None


@dataclass(frozen=True)
class Process:
    pid: int
    argv: tuple
    exe: Path

    def cwd(self):
        return Path(procinfo.cwd(self.pid, Path(procinfo.ROOT))).resolve(strict=True)

    def runs(self, command):
        if '/' in command:
            target = Path(command)
            if not target.is_absolute():
                target = self.cwd() / target
        else:
            target = shutil.which(command)
        return target is not None and self.exe == Path(target).resolve()


def launch_chain(process, configured_launches):
    """Return the possible child forms of a verified head, or None for an unverified head."""
    argv = process.argv
    for declaration in configured_launches:
        command = declaration.argv
        launch = npm_launch(command)
        if launch:
            args, binary = launch
            if ((argv == command or argv == ('npm', 'exec', *args)
                    or argv[:1] == ('npm exec ' + ' '.join(args),) and not any(argv[1:]))
                    and process.runs('node') and process.cwd() == declaration.cwd):
                return binary, args[1:], declaration.cwd
        elif argv == command and process.runs(command[0]) and process.cwd() == declaration.cwd:
            return ()
    return None


def chain_member(process, chain, depth):
    argv = process.argv
    binary, args, cwd = chain
    if process.cwd() != cwd:
        return False
    if depth == 0:
        # libnpmexec quotes the executable. promise-spawn appends the fixed args to the script.
        script = ' '.join((f"'{binary}'", *args))
        return argv in (('sh', '-c', script), ('/bin/sh', '-c', script)) and process.runs('/bin/sh')
    if depth == 1:
        if len(argv) < 2 or argv[0] != 'node' or argv[2:] != args or not process.runs('node'):
            return False
        path = Path(argv[1])
        return (path.is_absolute() and len(path.parts) >= 6 and '..' not in path.parts
                and path.parts[-5] == '_npx' and re.fullmatch(r'[0-9a-f]+', path.parts[-4]) is not None
                and path.parts[-3:] == ('node_modules', '.bin', binary))
    return False

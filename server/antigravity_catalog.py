"""Read-only catalog for Antigravity CLI panes."""
import getpass
import json
import os
from pathlib import Path
import re

from catalog_metadata import front_matter, metadata_text, short
import paths


# Antigravity CLI 1.5.28 slash menu, captured live in server/fixtures/antigravity_1.5.28_commands.
COMMANDS_FILE = Path(__file__).with_name('antigravity_commands.json')
COMMANDS_VERSION = '1.5.28'


def _load_commands():
    try:
        data = json.loads(COMMANDS_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return (), ()
    builtins = tuple(
        (item['name'], item['description'], tuple(item.get('aliases') or ()), item.get('hint', ''),
         bool(item.get('takes_arg')), item.get('opens', 'none'))
        for item in data.get('commands') or ()
        if isinstance(item, dict) and isinstance(item.get('name'), str) and isinstance(item.get('description'), str)
    )
    skills = tuple(
        (item['name'], item['description'], item.get('hint', ''), bool(item.get('takes_arg')))
        for item in data.get('bundled_skills') or ()
        if isinstance(item, dict) and isinstance(item.get('name'), str) and isinstance(item.get('description'), str)
    )
    return builtins, skills


COMMANDS, BUNDLED_SKILLS = _load_commands()

CUSTOM_DIRS = ('.agents', '.agent', '_agents', '_agent')
SKILL_FILE = ('SKILL.md',)
PLUGIN_FILES = ('.antigravity-plugin/plugin.json', 'plugin.json', '.gemini-plugin/plugin.json')
COMMAND_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*')
MANIFEST_LIMIT = 1024 * 1024


def object_value(value):
    return value if isinstance(value, dict) else {}


def configuration(path):
    try:
        value = json.loads(metadata_text(path, MANIFEST_LIMIT, whole=True))
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def string_set(value):
    return {part for part in value if isinstance(part, str)} if isinstance(value, list) else set()


def entries(config, key):
    value = config.get(key)
    return (entry for entry in value if isinstance(entry, dict)) if isinstance(value, list) else ()


def workspace_roots(cwd):
    """Yield customization directories in precedence order, from the repository root inward."""
    if not cwd:
        return
    try:
        workspace = Path(cwd).resolve()
    except (OSError, RuntimeError):
        return
    lineage = (workspace, *workspace.parents)
    repo = next((folder for folder in lineage if (folder / '.git').exists()), workspace)
    config = configuration(repo / '.gemini' / 'config.json') or {}
    personal = config.get('personal_customization_dir')
    if isinstance(personal, str) and personal and '\0' not in personal:
        user = os.environ.get('USER') or os.environ.get('USERNAME') or getpass.getuser()
        yield repo / personal.replace('{user}', user) / '.agents', repo, repo, 'personal workspace'
    for folder in reversed(lineage[:lineage.index(repo) + 1]):
        for custom in CUSTOM_DIRS:
            yield folder / custom, folder, repo, 'workspace'


def marker(folder, filenames):
    try:
        return next((folder / name for name in filenames if (folder / name).is_file()), None)
    except OSError:
        return None


def customizations(folder, filenames, include=()):
    """List marked folders one level deep, plus explicitly named nested folders."""
    try:
        if folder.name == Path(filenames[0]).name and folder.is_file():
            parent = folder.parent
            if parent.name in ('.antigravity-plugin', '.gemini-plugin'):
                parent = parent.parent
            return [(parent.name, parent)]
        if marker(folder, filenames):
            return [(folder.name, folder)]
        found = {child.name: child for child in folder.iterdir() if marker(child, filenames)}
    except OSError:
        return []
    for name in include:
        path = Path(name)
        if len(path.parts) > 1 and not path.is_absolute() and '..' not in path.parts and marker(folder / path, filenames):
            found[path.as_posix()] = folder / path
    return sorted(found.items())


def declared_path(value, base, fallback):
    if not isinstance(value, str) or not value or '\0' in value:
        return None
    local = base / value
    try:
        return local if local.exists() else fallback / value
    except OSError:
        return None


def accepted(found, options):
    include = string_set(options.get('include_only'))
    exclude = string_set(options.get('exclude'))
    for relative, folder in found:
        names = {relative, folder.name}
        if (not include or names & include) and not names & exclude:
            yield relative, folder


def manifest_folders(path, base, fallback, filenames, hidden, cache, active=()):
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return ()
    # An inheritance cycle (including through a symlink) must not break the catalog.
    if resolved in active or len(active) >= 32:
        return ()
    key = resolved, base, fallback
    if key in cache:
        return cache[key]
    config = configuration(path) or {}
    hidden.update(string_set(config.get('exclude')))
    found = {}
    for entry in entries(config, 'inherits'):
        inherited = declared_path(entry.get('path'), base, fallback)
        if inherited is None or inherited.suffix != '.json':
            continue
        directory = inherited.parent
        anchor = directory.parent if directory.name in CUSTOM_DIRS else directory
        included = manifest_folders(inherited, anchor, anchor, filenames, hidden, cache, (*active, resolved))
        found.update(dict.fromkeys(accepted(included, entry)))
    for entry in entries(config, 'entries'):
        location = declared_path(entry.get('path'), base, fallback)
        if location is not None:
            folders = customizations(location, filenames, string_set(entry.get('include_only')))
            found.update(dict.fromkeys(accepted(folders, entry)))
    result = cache[key] = tuple(found)
    return result


def discover(roots, kind, filenames):
    hidden = set()
    found = []
    cache = {}
    for folder, base, fallback, source in roots:
        locations = customizations(folder / kind, filenames)
        locations.extend(manifest_folders(folder / (kind + '.json'), base, fallback, filenames, hidden, cache))
        found.extend((relative, location, source) for relative, location in locations)
    return found, hidden


def add_skill(commands, folder, prefix='', hidden=(), relative=''):
    meta = front_matter(folder / 'SKILL.md')
    name = meta.get('name') or folder.name
    description = short(meta.get('description'))
    command = prefix + name
    if description and COMMAND_NAME.fullmatch(name) and not any(key in hidden for key in (name, command, folder.name, relative)):
        commands.setdefault(command, {'name': command, 'description': description, 'aliases': [],
                                      'hint': meta.get('argument-hint', ''), 'kind': 'skill'})


def add_mcp(mcp, path, source, prefix=''):
    config = configuration(path) or {}
    for name, server in object_value(config.get('mcpServers')).items():
        if name and isinstance(server, dict):
            name = prefix + name
            mcp.setdefault(name, {'name': name, 'source': source})


def build(cwd):
    gemini = paths.ANTIGRAVITY.parent
    global_config = gemini / 'config'
    roots = list(workspace_roots(cwd))
    global_root = (global_config, global_config, global_config, 'global')
    commands = {}
    for name, text, aliases, hint, takes_arg, opens in COMMANDS:
        entry = {'name': name, 'description': short(text), 'aliases': list(aliases), 'hint': hint,
                 'kind': 'builtin', 'takesArg': takes_arg}
        if opens != 'none':
            entry['opens'] = opens
        commands[name] = entry
    for folder in (paths.ANTIGRAVITY / 'skills', gemini / 'skills'):
        for _, skill in customizations(folder, SKILL_FILE):
            add_skill(commands, skill)
    skills, hidden = discover([*roots, global_root], 'skills', SKILL_FILE)
    skills.extend((relative, skill, 'global')
                  for relative, skill in customizations(paths.HOME / '.agents' / 'skills', SKILL_FILE))
    for relative, skill, _ in skills:
        add_skill(commands, skill, hidden=hidden, relative=relative)

    plugins, mcp = {}, {}
    for folder, _, _, source in roots:
        add_mcp(mcp, folder / 'mcp_config.json', source)
    add_mcp(mcp, global_config / 'mcp_config.json', 'global')
    preference = object_value((configuration(global_config / 'config.json') or {}).get('plugins'))
    plugin_dirs, hidden_plugins = discover([*roots, global_root], 'plugins', PLUGIN_FILES)
    plugin_dirs.extend((relative, folder, 'built-in') for relative, folder in
                       customizations(paths.ANTIGRAVITY / 'builtin' / 'plugins', PLUGIN_FILES))
    for relative, folder, source in plugin_dirs:
        name = folder.name  # CLI namespaces skill names and keys plugin preferences by folder name.
        if name in plugins or name in hidden_plugins or relative in hidden_plugins or not COMMAND_NAME.fullmatch(name):
            continue
        manifest = marker(folder, PLUGIN_FILES)
        config = configuration(manifest) if manifest is not None else None
        if config is None:
            continue
        enabled = object_value(preference.get(name)).get('enabled')
        if not isinstance(enabled, bool):
            enabled = config.get('disabled') is not True
        plugins[name] = {'name': name, 'source': source, 'enabled': enabled}
        if enabled:
            for _, skill in customizations(folder / 'skills', SKILL_FILE):
                add_skill(commands, skill, prefix=name + ':', hidden=hidden)
            add_mcp(mcp, folder / 'mcp_config.json', 'plugin ' + name, prefix=name + '_')

    for name, text, hint, takes_arg in BUNDLED_SKILLS:
        if name not in hidden:
            commands.setdefault(name, {'name': name, 'description': short(text), 'aliases': [], 'hint': hint,
                                       'kind': 'skill', 'takesArg': takes_arg})
    return {'commands': list(commands.values()), 'plugins': list(plugins.values()), 'mcp': list(mcp.values()),
            'note': f'Based on local files and Antigravity CLI {COMMANDS_VERSION}. Check the terminal for your active commands and servers.'}

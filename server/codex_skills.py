"""Compact skill-to-task index for Codex tabs (B1549).

Codex 0.177.3 ships with `omit_skill_descriptions = true` by default, so the model sees only skill names and file
paths. Many shared skills in `~/.agents/skills` have names that do not state their task (e.g. `wayfinder`,
`wait-what`, `choreograph`, `break-ui`). Tether injects a short one-line-per-skill index into Codex's
`developer_instructions` (never into `~/.codex/AGENTS.md`, which is symlinked to `~/.claude/CLAUDE.md`).

The index:
- Reads enabled skills from project-local `.agents/skills` / `.codex/skills` (when `cwd` is given),
  `CODEX_HOME/skills`, and `HOME/.agents/skills`.
- Respects `[[skills.config]]` `enabled = false` in `CODEX_HOME/config.toml` (and skips hidden dirs like `.system`).
- Skips injection when `omit_skill_descriptions` is explicitly `false` in config or CLI `-c` overrides.
- Caps total output size so `developer_instructions` stays bounded and never threatens CLI `ARG_MAX`.
"""
import os
from pathlib import Path
import re

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

from catalog_metadata import front_matter
import paths

DESC_LIMIT = 110
MAX_CHARS = 12000
HEADER = (
    '## Available skills (when to use each)\n'
    'Codex hides skill descriptions (`omit_skill_descriptions`). '
    'Open a skill\'s `SKILL.md` only when the user\'s request clearly matches its task; '
    'ignore skills that do not fit.'
)


def _trim(text, limit=DESC_LIMIT):
    """Compact one-line summary truncated cleanly at a word boundary."""
    clean = ' '.join((text or '').split())
    if len(clean) <= limit:
        return clean
    cut = clean[:limit - 1]
    if ' ' in cut:
        cut = cut.rsplit(' ', 1)[0]
    return cut.rstrip(' ,;:-—–') + '…'


def _canon(path):
    try:
        return str(Path(path).resolve())
    except OSError:
        return os.path.abspath(str(path))


def _load_config(codex_home):
    if tomllib is None:
        return {}
    try:
        data = tomllib.loads((Path(codex_home) / 'config.toml').read_text(encoding='utf-8', errors='replace'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _cli_feature_tokens(cli_args):
    """Yield ('config', 'k=v') | ('enable', feat) | ('disable', feat) | ('profile', name) in CLI order."""
    idx = 0
    while idx < len(cli_args):
        arg = cli_args[idx]
        if arg == '--':
            break
        if arg in ('-c', '--config') and idx + 1 < len(cli_args):
            yield 'config', cli_args[idx + 1]
            idx += 2
        elif arg.startswith('--config='):
            yield 'config', arg[len('--config='):]
            idx += 1
        elif arg.startswith('-c') and len(arg) > 2 and not arg.startswith('--'):
            yield 'config', arg[3:] if arg.startswith('-c=') else arg[2:]
            idx += 1
        elif arg == '--enable' and idx + 1 < len(cli_args):
            yield 'enable', cli_args[idx + 1]
            idx += 2
        elif arg.startswith('--enable='):
            yield 'enable', arg[len('--enable='):]
            idx += 1
        elif arg == '--disable' and idx + 1 < len(cli_args):
            yield 'disable', cli_args[idx + 1]
            idx += 2
        elif arg.startswith('--disable='):
            yield 'disable', arg[len('--disable='):]
            idx += 1
        elif arg in ('-p', '--profile') and idx + 1 < len(cli_args):
            yield 'profile', cli_args[idx + 1]
            idx += 2
        elif arg.startswith('--profile='):
            yield 'profile', arg[len('--profile='):]
            idx += 1
        elif arg.startswith('-p') and len(arg) > 2 and not arg.startswith('--'):
            yield 'profile', arg[3:] if arg.startswith('-p=') else arg[2:]
            idx += 1
        else:
            idx += 1


def _omit_descriptions_disabled(config, cli_overrides=(), cli_args=()):
    """True only when omit_skill_descriptions is explicitly set to false in config, profile, or CLI flags.

    Handles `[features]`, `[profiles.<name>.features]`, `-c/--config features.omit_skill_descriptions=...`,
    and `--disable/--enable omit_skill_descriptions`. Note: separate `<profile>.config.toml` profile files
    are not loaded here.
    """
    disabled = None
    features = config.get('features')
    if isinstance(features, dict) and isinstance(features.get('omit_skill_descriptions'), bool):
        disabled = not features['omit_skill_descriptions']

    tokens = list(_cli_feature_tokens(cli_args))
    profile = None
    for kind, value in tokens:
        if kind == 'profile':
            profile = value
    if profile:
        profiles = config.get('profiles')
        prof_table = profiles.get(profile) if isinstance(profiles, dict) else None
        prof_features = prof_table.get('features') if isinstance(prof_table, dict) else None
        if isinstance(prof_features, dict) and isinstance(prof_features.get('omit_skill_descriptions'), bool):
            disabled = not prof_features['omit_skill_descriptions']

    for item in cli_overrides:
        key, sep, value = item.partition('=')
        if sep and key.strip() == 'features.omit_skill_descriptions':
            val = value.strip().strip('"\'').lower()
            if val == 'false':
                disabled = True
            elif val == 'true':
                disabled = False

    for kind, value in tokens:
        if kind == 'config':
            key, sep, val_raw = value.partition('=')
            if sep and key.strip() == 'features.omit_skill_descriptions':
                val = val_raw.strip().strip('"\'').lower()
                if val == 'false':
                    disabled = True
                elif val == 'true':
                    disabled = False
        elif kind == 'disable' and value.strip() == 'omit_skill_descriptions':
            disabled = True
        elif kind == 'enable' and value.strip() == 'omit_skill_descriptions':
            disabled = False

    return bool(disabled)


def _disabled_paths(config):
    """Set of canonical SKILL.md paths explicitly disabled via [[skills.config]]."""
    skills = config.get('skills')
    entries = skills.get('config') if isinstance(skills, dict) else None
    if not isinstance(entries, list):
        return set()
    state = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_path = entry.get('path')
        enabled = entry.get('enabled')
        if isinstance(raw_path, str) and raw_path and isinstance(enabled, bool):
            state[_canon(raw_path)] = enabled
    return {path for path, enabled in state.items() if not enabled}


def _skill_folders(cwd, codex_home, home):
    """Skill roots in Codex precedence order (project-local first, then user Codex skills, then shared skills)."""
    folders = []
    if cwd:
        try:
            project = Path(cwd).resolve()
        except OSError:
            project = None
        if project and project.is_dir():
            ancestors = [project, *project.parents]
            root = next((folder for folder in ancestors if (folder / '.git').exists()), project)
            folders += [folder / '.agents' / 'skills' for folder in reversed(ancestors[:ancestors.index(root) + 1])]
            folders.append(project / '.codex' / 'skills')
    folders += [Path(codex_home) / 'skills', Path(home) / '.agents' / 'skills']
    seen, out = set(), []
    for folder in folders:
        key = _canon(folder)
        if key not in seen:
            seen.add(key)
            out.append(folder)
    return out


def collect(cwd=None, *, codex_home=None, home=None, cli_overrides=(), cli_args=(), ignore_user_config=False):
    """Return [(name, short_description)] for enabled skills, or [] when descriptions are not omitted."""
    codex_home = Path(codex_home or os.environ.get('CODEX_HOME') or paths.CODEX)
    home = Path(home or paths.HOME)
    config = {} if ignore_user_config else _load_config(codex_home)
    if _omit_descriptions_disabled(config, cli_overrides=cli_overrides, cli_args=cli_args):
        return []
    disabled = _disabled_paths(config)
    seen = set()
    items = []
    for folder in _skill_folders(cwd, codex_home, home):
        if not folder.is_dir():
            continue
        try:
            children = sorted(folder.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in children:
            if child.name.startswith('.') or not child.is_dir():
                continue
            skill_file = child / 'SKILL.md'
            if not skill_file.is_file():
                continue
            if _canon(skill_file) in disabled:
                continue
            meta = front_matter(skill_file)
            name = (meta.get('name') or child.name).strip()
            if not name or not re.fullmatch(r'[^\s\r\n]+', name) or name in seen:
                continue
            desc = _trim(meta.get('description'))
            if not desc:
                continue
            seen.add(name)
            items.append((name, desc))
    return items


def render(cwd=None, *, codex_home=None, home=None, cli_overrides=(), cli_args=(), ignore_user_config=False, max_chars=MAX_CHARS):
    """Render the compact skill index for Codex `developer_instructions`, or '' when empty/not needed."""
    items = collect(
        cwd=cwd,
        codex_home=codex_home,
        home=home,
        cli_overrides=cli_overrides,
        cli_args=cli_args,
        ignore_user_config=ignore_user_config,
    )
    if not items:
        return ''
    lines = [HEADER]
    used = len(HEADER)
    omitted = 0
    for idx, (name, desc) in enumerate(items):
        line = f'- `{name}`: {desc}'
        # Reserve room for a possible truncation note.
        if used + 1 + len(line) + 40 > max_chars:
            omitted = len(items) - idx
            break
        lines.append(line)
        used += 1 + len(line)
    if omitted:
        lines.append(f'({omitted} more skills omitted for length.)')
    return '\n'.join(lines)

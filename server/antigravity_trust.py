"""Per-session auto-trust for Tether-created linked worktrees in Antigravity (B1428, B1436).

In agy 1.5.30 (`store.(*Manager).initWorkspaceDirs` -> `isStartupWorkspaceTrusted`), startup trusts a
folder without showing the trust prompt if and only if EITHER:
1. `<agy home>/.gemini/antigravity-cli/settings.json` has `trustedWorkspaces` containing the exact path, OR
2. `<agy home>/.gemini/config/projects/*.json` contains an `exa.project_pb.Project` JSON file whose
   `projectResources.resources` (`project_resources.resources`) has a `folderUri` or `gitFolder.folderUri`
   matching the folder via `project.HasResource` + `types.WorkspaceURIEqualsPath` (exact folder only; no
   parent/child/git-root inheritance, no `environments`, no `workspace_trust.pbtxt`).

agy 1.5.30 honors per-session `--settings '{"trustedWorkspaces":["<dir>"]}'` without ever modifying
settings.json or project files.

When Tether launches an Antigravity tab in a worktree it just created:
1. Verify the held open O_DIRECTORY fd and identity from worktrees.create, rejecting symlinks on <main>-wt,
   <wt>, and Git metadata, and checking bidirectional linkage + Git 2.43.0 is_git_directory / refname rules.
2. Read-only (O_NOFOLLOW on every home/config/projects component and file, regular single-link user-owned
   files, bounded directory enumeration and byte volume, strict iterative RFC 8259 JSON refusing duplicate
   keys, non-finite numbers, excessive depth, and complete `exa.project_pb.Project` schema/oneof/alias
   validation) check that the launch home trusts `realpath(main)` under agy 1.5.30's rule. Project-derived
   trust is gated on the installed agy binary matching a verified version (`VERIFIED_AGY_VERSIONS`), and
   matching project files plus the `projects/` directory identity are re-opened and re-validated after the
   scan before granting trust. Any format, version, or safety mismatch refuses trust and logs the detected
   agy version without ever raising.
3. Re-verify the worktree identity and Git linkage right after reading agy's trust stores (immediately
   before building the launch command).
4. Return {'trustedWorkspaces': [realpath(wt)]} to merge into that launch's single --settings flag, or {} on
   any doubt so agy shows its normal trust prompt. Never writes settings.json or project files.
"""
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import threading

import paths

LOG = logging.getLogger(__name__)

VERIFIED_AGY_VERSION = '1.5.30'
VERIFIED_AGY_VERSIONS = frozenset({VERIFIED_AGY_VERSION})
SETTINGS_NAME = 'settings.json'
PROJECTS_TAIL = ('.gemini', 'config', 'projects')
MAX_GIT_META_BYTES = 64 * 1024
MAX_SETTINGS_BYTES = 4 * 1024 * 1024
MAX_PROJECT_JSON_BYTES = 1024 * 1024
MAX_PROJECTS_TOTAL_BYTES = 8 * 1024 * 1024
MAX_PROJECT_FILES = 1024
MAX_PROJECT_DIR_ENTRIES = 2048
MAX_JSON_DEPTH = 256
_JSON_WS = ' \t\n\r'
_JSON_NUM = re.compile(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')
_JSON_INT = re.compile(r'-?(?:0|[1-9][0-9]*)')
_HEX = set('0123456789abcdefABCDEF')
_GIT_OID = re.compile(r'^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$')
_BAD_REF_CHARS = set(' ~^:?*[\\')
_PROTO_TIMESTAMP_RE = re.compile(
    r'^([0-9]{4})-([0-9]{2})-([0-9]{2})T'
    r'([0-9]{2}):([0-9]{2}):([0-9]{2})'
    r'(?:\.([0-9]{1,9}))?'
    r'(Z|([+-])([0-9]{2}):([0-9]{2}))$'
)

# Complete transitive protobuf schema of `exa.project_pb.Project` extracted from agy 1.5.30.
# Maps enum name -> (frozenset of valid enum value names, frozenset of valid integer values).
_PROJECT_ENUMS = {
    'BackendType': (
        frozenset({
            'BACKEND_TYPE_UNSPECIFIED', 'BACKEND_TYPE_LOCAL',
            'BACKEND_TYPE_REMOTE_AICODE', 'BACKEND_TYPE_REMOTE_ENTERPRISE',
            'BACKEND_TYPE_REMOTE_CONTROL',
        }),
        frozenset({0, 1, 2, 3, 4}),
    ),
    'ForkType': (
        frozenset({
            'FORK_TYPE_UNSPECIFIED', 'FORK_TYPE_PIPER', 'FORK_TYPE_JJ', 'FORK_TYPE_FIG',
        }),
        frozenset({0, 1, 2, 3}),
    ),
    'AgentSettingPolicy': (
        frozenset({
            'AGENT_SETTING_POLICY_UNSPECIFIED', 'AGENT_SETTING_POLICY_ALLOW',
            'AGENT_SETTING_POLICY_ASK', 'AGENT_SETTING_POLICY_DENY',
        }),
        frozenset({0, 1, 2, 3}),
    ),
    'CascadeCommandsAutoExecution': (
        frozenset({
            'CASCADE_COMMANDS_AUTO_EXECUTION_UNSPECIFIED',
            'CASCADE_COMMANDS_AUTO_EXECUTION_OFF',
            'CASCADE_COMMANDS_AUTO_EXECUTION_AUTO',
            'CASCADE_COMMANDS_AUTO_EXECUTION_EAGER',
            'CASCADE_COMMANDS_AUTO_EXECUTION_PROCEED_IN_SANDBOX',
        }),
        frozenset({0, 1, 2, 3, 4}),
    ),
    'ArtifactReviewMode': (
        frozenset({
            'ARTIFACT_REVIEW_MODE_UNSPECIFIED', 'ARTIFACT_REVIEW_MODE_ALWAYS',
            'ARTIFACT_REVIEW_MODE_TURBO', 'ARTIFACT_REVIEW_MODE_AUTO',
        }),
        frozenset({0, 1, 2, 3}),
    ),
    'AgentPermissionPreset': (
        frozenset({
            'AGENT_PERMISSION_PRESET_UNSPECIFIED', 'AGENT_PERMISSION_PRESET_DEFAULT',
            'AGENT_PERMISSION_PRESET_REQUEST_REVIEW', 'AGENT_PERMISSION_PRESET_TURBO',
            'AGENT_PERMISSION_PRESET_VETTED', 'AGENT_PERMISSION_PRESET_NONE',
            'AGENT_PERMISSION_PRESET_AUTO',
        }),
        frozenset({0, 1, 2, 3, 4, 5, 6}),
    ),
}

# Maps message name -> {json_or_proto_key: (canonical_proto_name, field_type, oneof_group_or_None)}.
_PROJECT_SCHEMA = {
    'Project': {
        'id': ('id', 'str', None),
        'name': ('name', 'str', None),
        'projectResources': ('project_resources', 'msg:Resources', None),
        'project_resources': ('project_resources', 'msg:Resources', None),
        'environments': ('environments', 'msg:Environments', None),
        'projectConversations': ('project_conversations', 'msg:ProjectConversations', None),
        'project_conversations': ('project_conversations', 'msg:ProjectConversations', None),
        'permissionGrants': ('permission_grants', 'msg:PermissionGrants', None),
        'permission_grants': ('permission_grants', 'msg:PermissionGrants', None),
        'settings': ('settings', 'msg:ProjectSettings', None),
        'updatedAt': ('updated_at', 'timestamp', None),
        'updated_at': ('updated_at', 'timestamp', None),
        'isWorkspaceOnly': ('is_workspace_only', 'bool', None),
        'is_workspace_only': ('is_workspace_only', 'bool', None),
        'archived': ('archived', 'bool', None),
        'backendType': ('backend_type', 'enum:BackendType', None),
        'backend_type': ('backend_type', 'enum:BackendType', None),
        'coordinator': ('coordinator', 'msg:CoordinatorConfig', None),
        'sidecar': ('sidecar', 'msg:SidecarProjectConfig', None),
    },
    'Resources': {
        'resources': ('resources', 'rep:msg:Resource', None),
    },
    'Resource': {
        'folderUri': ('folder_uri', 'str', 'type'),
        'folder_uri': ('folder_uri', 'str', 'type'),
        'google3': ('google3', 'msg:Google3', 'type'),
        'gitFolder': ('git_folder', 'msg:GitFolder', 'type'),
        'git_folder': ('git_folder', 'msg:GitFolder', 'type'),
        'remoteResource': ('remote_resource', 'msg:RemoteResource', 'type'),
        'remote_resource': ('remote_resource', 'msg:RemoteResource', 'type'),
    },
    'Google3': {
        'forkType': ('fork_type', 'enum:ForkType', None),
        'fork_type': ('fork_type', 'enum:ForkType', None),
    },
    'GitFolder': {
        'folderUri': ('folder_uri', 'str', None),
        'folder_uri': ('folder_uri', 'str', None),
        'defaultBranch': ('default_branch', 'str', None),
        'default_branch': ('default_branch', 'str', None),
        'allowWrite': ('allow_write', 'bool', None),
        'allow_write': ('allow_write', 'bool', None),
    },
    'RemoteResource': {
        'type': ('type', 'str', None),
        'resourceId': ('resource_id', 'str', None),
        'resource_id': ('resource_id', 'str', None),
        'displayName': ('display_name', 'str', None),
        'display_name': ('display_name', 'str', None),
        'iconUrl': ('icon_url', 'str', None),
        'icon_url': ('icon_url', 'str', None),
        'url': ('url', 'str', None),
        'isPrivate': ('is_private', 'bool', None),
        'is_private': ('is_private', 'bool', None),
        'defaultBranch': ('default_branch', 'str', None),
        'default_branch': ('default_branch', 'str', None),
    },
    'Environments': {
        'environments': ('environments', 'rep:msg:Environment', None),
    },
    'Environment': {
        'id': ('id', 'str', None),
        'name': ('name', 'str', None),
        'resources': ('resources', 'msg:Resources', None),
    },
    'ProjectConversations': {
        'conversations': ('conversations', 'rep:msg:ProjectConversation', None),
    },
    'ProjectConversation': {
        'conversationId': ('conversation_id', 'str', None),
        'conversation_id': ('conversation_id', 'str', None),
        'environmentId': ('environment_id', 'str', None),
        'environment_id': ('environment_id', 'str', None),
    },
    'PermissionGrants': {
        'permissionGrants': ('permission_grants', 'msg:PermissionGrantsConfig', None),
        'permission_grants': ('permission_grants', 'msg:PermissionGrantsConfig', None),
        'v2Migrated': ('v2_migrated', 'bool', None),
        'v2_migrated': ('v2_migrated', 'bool', None),
        'v2GeCleanupDone': ('v2_ge_cleanup_done', 'bool', None),
        'v2_ge_cleanup_done': ('v2_ge_cleanup_done', 'bool', None),
    },
    'PermissionGrantsConfig': {
        'allow': ('allow', 'rep:str', None),
        'deny': ('deny', 'rep:str', None),
        'ask': ('ask', 'rep:str', None),
    },
    'ProjectSettings': {
        'fileAccessPolicy': ('file_access_policy', 'enum:AgentSettingPolicy', None),
        'file_access_policy': ('file_access_policy', 'enum:AgentSettingPolicy', None),
        'internetPolicy': ('internet_policy', 'enum:AgentSettingPolicy', None),
        'internet_policy': ('internet_policy', 'enum:AgentSettingPolicy', None),
        'sandboxMode': ('sandbox_mode', 'bool', None),
        'sandbox_mode': ('sandbox_mode', 'bool', None),
        'autoExecutionPolicy': ('auto_execution_policy', 'enum:CascadeCommandsAutoExecution', None),
        'auto_execution_policy': ('auto_execution_policy', 'enum:CascadeCommandsAutoExecution', None),
        'artifactReviewMode': ('artifact_review_mode', 'enum:ArtifactReviewMode', None),
        'artifact_review_mode': ('artifact_review_mode', 'enum:ArtifactReviewMode', None),
        'enablePermissionedGithub': ('enable_permissioned_github', 'bool', None),
        'enable_permissioned_github': ('enable_permissioned_github', 'bool', None),
        'shellSetupScript': ('shell_setup_script', 'str', None),
        'shell_setup_script': ('shell_setup_script', 'str', None),
        'permissionPreset': ('permission_preset', 'enum:AgentPermissionPreset', None),
        'permission_preset': ('permission_preset', 'enum:AgentPermissionPreset', None),
        'securityPlugins': ('security_plugins', 'map:SecurityPluginSettings', None),
        'security_plugins': ('security_plugins', 'map:SecurityPluginSettings', None),
    },
    'SecurityPluginSettings': {
        'cli': ('cli', 'msg:SecurityPluginToggle', None),
        'vetted': ('vetted', 'msg:SecurityPluginToggle', None),
    },
    'SecurityPluginToggle': {
        'enabled': ('enabled', 'bool', None),
    },
    'CoordinatorConfig': {
        'goal': ('goal', 'str', None),
        'icon': ('icon', 'str', None),
        'color': ('color', 'str', None),
        'instructions': ('instructions', 'str', None),
    },
    'SidecarProjectConfig': {
        'sidecarId': ('sidecar_id', 'str', None),
        'sidecar_id': ('sidecar_id', 'str', None),
    },
}

_version_lock = threading.Lock()
_version_cache = (None, 'unknown')


class _Unsafe(Exception):
    """Any path, identity, Git metadata, file, JSON or schema check that requires refusing trust."""


class _SessionTrust(dict):
    """Session settings dict carrying an optional pinned absolute agy binary for project-derived trust."""

    def __init__(self, data, *, agy_binary=None):
        super().__init__(data)
        self.agy_binary = agy_binary


def _is_recognized_agy_binary(path_str):
    """Return True iff the resolved executable basename is recognized as Antigravity by agents.py."""
    import agents
    return os.path.basename(path_str) in agents.ANTIGRAVITY_PROCESS_NAMES


def session_binary(settings):
    """Return the verified absolute agy executable path bound to `settings`, or None."""
    binary = getattr(settings, 'agy_binary', None)
    if (isinstance(binary, str) and binary and os.path.isabs(binary)
            and not any(ord(ch) < 32 or ord(ch) == 127 for ch in binary)
            and _is_recognized_agy_binary(binary)):
        return binary
    return None


def _resolve_agy_executable():
    """Return (resolved_abs_path, full_stat_key) for the server's agy executable, or (None, None). Never raises."""
    try:
        import antigravity_provider
        binary = antigravity_provider.agy_binary()
        if not binary:
            return None, None
        resolved = Path(binary).resolve(strict=True)
        path_str = str(resolved)
        if not os.path.isabs(path_str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in path_str):
            return None, None
        info = resolved.stat()
        if not stat.S_ISREG(info.st_mode) or not os.access(path_str, os.X_OK):
            return None, None
        key = (path_str, info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size, info.st_mtime_ns)
        return path_str, key
    except Exception:  # noqa: BLE001 - non-throwing helper
        return None, None


def _verified_agy_executable():
    """Return (resolved_abs_path_or_None, version_str) cached by full executable identity. Never raises."""
    path_str, key = _resolve_agy_executable()
    if not path_str or key is None:
        return None, 'unknown'
    global _version_cache
    try:
        with _version_lock:
            if _version_cache[0] == key:
                return path_str, _version_cache[1]
        proc = subprocess.run(
            [path_str, '--version'],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=2, check=False,
        )
        version = ''
        if proc.returncode == 0 and proc.stdout:
            decoded = (proc.stdout.decode('utf-8', errors='replace')
                       if isinstance(proc.stdout, (bytes, bytearray))
                       else str(proc.stdout))
            lines = [line.strip() for line in decoded.splitlines() if line.strip()]
            if lines:
                version = lines[0]
        result = version or 'unknown'
        with _version_lock:
            _version_cache = (key, result)
        return path_str, result
    except Exception:  # noqa: BLE001 - non-throwing helper
        return path_str, 'unknown'


def _agy_version():
    """Return the installed agy --version string (cached by executable identity) or 'unknown'. Never raises."""
    return _verified_agy_executable()[1]


def _log_refusal(reason):
    """Log a trust refusal with the detected agy version. Never raises."""
    try:
        LOG.warning(
            'Antigravity worktree trust refused (%s; agy %s, verified %s)',
            reason, _agy_version(), VERIFIED_AGY_VERSION,
        )
    except Exception:  # noqa: BLE001 - never abort launch from logging
        pass


def agy_home(credential=None):
    """The HOME directory of this Antigravity launch, unresolved so symlink checks run on the real path."""
    import antigravity_provider
    if credential == antigravity_provider.VERTEX:
        return antigravity_provider.VERTEX_HOME
    return paths.HOME


def _canon(path):
    if path is None:
        return None
    try:
        return os.path.realpath(path, strict=True)
    except (OSError, ValueError, TypeError):
        return None


def _open_dir_walk(path, *, tail=()):
    """Walk `path` (and optional `tail` subdirectories) component-by-component with O_NOFOLLOW.

    Returns an open O_DIRECTORY fd, or None when a component does not exist.
    Raises _Unsafe on symlinks, non-directories, '..' segments or unsafe paths.
    """
    try:
        raw = os.fspath(path)
    except TypeError as exc:
        raise _Unsafe('Invalid directory path') from exc
    if not isinstance(raw, str) or not raw or '\0' in raw or not os.path.isabs(raw):
        raise _Unsafe('Directory path must be absolute')
    if '..' in Path(raw).parts:
        raise _Unsafe('Directory path must not contain ".."')
    target = Path(os.path.normpath(raw))
    nofollow = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(target.anchor, nofollow)
    except OSError as exc:
        raise _Unsafe(f'Cannot open root {target.anchor}: {exc}') from exc
    try:
        for index, part in enumerate(target.parts[1:]):
            # macOS maps top-level /tmp -> /private/tmp and /var -> /private/var.
            flags = (os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_CLOEXEC', 0)
                     if sys.platform == 'darwin' and index == 0 and part in ('tmp', 'var')
                     else nofollow)
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                os.close(fd)
                return None
            except OSError as exc:
                raise _Unsafe(f'Unsafe directory component {part!r}: {exc}') from exc
            os.close(fd)
            fd = child
        for part in tail:
            try:
                child = os.open(part, nofollow, dir_fd=fd)
            except FileNotFoundError:
                os.close(fd)
                return None
            except OSError as exc:
                raise _Unsafe(f'Unsafe directory component {part!r}: {exc}') from exc
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _walk_git_dir(raw_path, *, start_fd):
    """Walk a git metadata directory path WITHOUT lexical normalization, using O_NOFOLLOW at every step.

    Because '..' is traversed by the kernel on the live directory fd rather than stripped lexically,
    'missing/..' and 'symlink/..' both fail.
    """
    if not isinstance(raw_path, str) or not raw_path or '\0' in raw_path:
        raise _Unsafe('Empty or invalid git path')
    nofollow = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    is_abs = raw_path.startswith('/')
    if is_abs:
        rest = raw_path[1:]
        if not rest:
            raise _Unsafe('Git path cannot be root')
        parts = rest.split('/')
        try:
            fd = os.open('/', nofollow)
        except OSError as exc:
            raise _Unsafe(f'Cannot open /: {exc}') from exc
    else:
        parts = raw_path.split('/')
        try:
            fd = os.dup(start_fd)
        except OSError as exc:
            raise _Unsafe(f'Cannot dup start fd: {exc}') from exc
    try:
        for index, part in enumerate(parts):
            if not part or part == '.':
                raise _Unsafe(f'Invalid git path segment in {raw_path!r}')
            flags = (os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_CLOEXEC', 0)
                     if is_abs and sys.platform == 'darwin' and index == 0 and part in ('tmp', 'var')
                     else nofollow)
            try:
                child = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                raise _Unsafe(f'Cannot traverse git path segment {part!r}: {exc}') from exc
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _read_git_meta_line(name, *, dir_fd):
    """Read one regular, non-symlink git metadata file (<= 64 KiB) and return (single_line, (dev, ino)).

    Matches Git 2.43.0 setup.c read_gitfile_gently line handling: strips only trailing CR/LF, preserves
    all other characters verbatim, and rejects multi-line or NUL-containing files.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        raise _Unsafe(f'Cannot open git metadata {name!r}: {exc}') from exc
    try:
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_GIT_META_BYTES:
                raise _Unsafe(f'Git metadata {name!r} is not a small regular file')
            data = handle.read(MAX_GIT_META_BYTES + 1)
    except _Unsafe:
        raise
    except OSError as exc:
        raise _Unsafe(f'Cannot read git metadata {name!r}: {exc}') from exc
    if len(data) > MAX_GIT_META_BYTES or b'\0' in data:
        raise _Unsafe(f'Git metadata {name!r} is oversized or contains NUL')
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise _Unsafe(f'Git metadata {name!r} is not UTF-8') from exc
    line = text.rstrip('\r\n')
    if not line or '\n' in line or '\r' in line:
        raise _Unsafe(f'Git metadata {name!r} is empty or multi-line')
    return line, (info.st_dev, info.st_ino)


def _valid_git_refname(ref):
    """Validate a symbolic HEAD target like Git 2.43.0 path.c:662-677 and refs.c check_refname_format.

    Must start with 'refs/' and have valid non-empty slash-separated components.
    """
    if not isinstance(ref, str) or not ref.startswith('refs/') or ref.endswith('/') or ref.endswith('.'):
        return False
    if '..' in ref or '@{' in ref or '//' in ref:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f or ch in _BAD_REF_CHARS for ch in ref):
        return False
    parts = ref.split('/')
    if len(parts) < 2:
        return False
    for part in parts[1:]:
        if not part or part == '@' or part.startswith('.') or part.endswith('.lock'):
            return False
    return True


def _validate_head_file(dir_fd, *, expected_ref=None):
    """Verify HEAD in `dir_fd` is a regular, non-symlink file matching Git 2.43.0 validate_headref."""
    line, _ = _read_git_meta_line('HEAD', dir_fd=dir_fd)
    if expected_ref is not None:
        if not _valid_git_refname(expected_ref) or line != 'ref: ' + expected_ref:
            raise _Unsafe(f'HEAD does not match expected branch ref: {line!r}')
        return
    if line.startswith('ref: '):
        if not _valid_git_refname(line[len('ref: '):]):
            raise _Unsafe(f'Invalid symbolic HEAD ref: {line!r}')
        return
    if not _GIT_OID.fullmatch(line):
        raise _Unsafe(f'Invalid HEAD content: {line!r}')


def _verify_linked_worktree(worktree_path, wt_fd, wt_identity, *, expected_main=None, expected_branch=None):
    """Verify a newly created linked worktree on its held open O_DIRECTORY fd and identity.

    Returns (realpath(wt), realpath(main)) or None on any doubt. Never normalizes git metadata paths
    before traversing them with O_NOFOLLOW, requires exact Git 2.43.0 'gitdir: ' syntax, checks
    worktree HEAD (matching `expected_branch` when provided), common objects/ and refs/, and main HEAD.
    """
    if not isinstance(wt_fd, int) or wt_fd < 0:
        return None
    if (not isinstance(wt_identity, tuple) or len(wt_identity) != 2
            or not all(isinstance(v, int) for v in wt_identity)):
        return None
    try:
        raw = os.fspath(worktree_path)
    except TypeError:
        return None
    if not isinstance(raw, str) or not raw or '\0' in raw or not os.path.isabs(raw):
        return None
    if raw.endswith('/') or '//' in raw or '..' in Path(raw).parts or '.' in Path(raw).parts:
        return None
    wt_p = Path(raw)
    if not wt_p.name or wt_p.parent == wt_p:
        return None

    nofollow = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    fds = []

    def track(fd):
        fds.append(fd)
        return fd

    try:
        held_stat = os.fstat(wt_fd)
        if not stat.S_ISDIR(held_stat.st_mode) or held_stat.st_nlink <= 0:
            return None
        if (held_stat.st_dev, held_stat.st_ino) != wt_identity:
            return None

        # Confirm the path still resolves (without symlinks on any component) to the held directory fd.
        base_fd = _open_dir_walk(wt_p.parent)
        if base_fd is None:
            return None
        track(base_fd)
        reopened_wt_fd = track(os.open(wt_p.name, nofollow, dir_fd=base_fd))
        reopened_stat = os.fstat(reopened_wt_fd)
        if (reopened_stat.st_dev, reopened_stat.st_ino) != wt_identity:
            return None
        base_stat = os.fstat(base_fd)

        # Read <wt>/.git directly from the held wt_fd: exact Git setup.c 'gitdir: ' prefix required.
        dot_git_line, dot_git_id = _read_git_meta_line('.git', dir_fd=wt_fd)
        if not dot_git_line.startswith('gitdir: '):
            return None
        target = dot_git_line[len('gitdir: '):]
        if not target:
            return None

        # Traverse git_dir without lexical normalization.
        git_dir_fd = track(_walk_git_dir(target, start_fd=wt_fd))
        worktrees_fd = track(os.open('..', nofollow, dir_fd=git_dir_fd))
        common_fd = track(os.open('..', nofollow, dir_fd=worktrees_fd))
        main_fd = track(os.open('..', nofollow, dir_fd=common_fd))

        # Check directory names via canonical path AND prove they match the traversed fds.
        git_dir_joined = target if target.startswith('/') else os.path.join(raw, target)
        git_dir_real = _canon(git_dir_joined)
        if git_dir_real is None:
            return None
        git_dir_p = Path(git_dir_real)
        if git_dir_p.parent.name != 'worktrees' or git_dir_p.parent.parent.name != '.git':
            return None
        git_dir_stat = os.fstat(git_dir_fd)
        common_stat = os.fstat(common_fd)
        main_stat = os.fstat(main_fd)
        if (os.lstat(git_dir_real).st_dev, os.lstat(git_dir_real).st_ino) != (git_dir_stat.st_dev, git_dir_stat.st_ino):
            return None
        common_path = git_dir_p.parent.parent
        main_path = common_path.parent
        if (os.lstat(common_path).st_dev, os.lstat(common_path).st_ino) != (common_stat.st_dev, common_stat.st_ino):
            return None
        if (os.lstat(main_path).st_dev, os.lstat(main_path).st_ino) != (main_stat.st_dev, main_stat.st_ino):
            return None

        # Read gitdir back-pointer and commondir from git_dir_fd and traverse both without normpath.
        # Git 2.43.0 worktree.c:297-306 rejects relative worktree gitdir back-pointers.
        back_line, _ = _read_git_meta_line('gitdir', dir_fd=git_dir_fd)
        commondir_line, _ = _read_git_meta_line('commondir', dir_fd=git_dir_fd)
        if not back_line.startswith('/') or back_line.endswith('/') or '/' not in back_line:
            return None
        back_parent, back_name = back_line.rsplit('/', 1)
        if back_name != '.git' or not back_parent:
            return None
        back_parent_fd = track(_walk_git_dir(back_parent, start_fd=git_dir_fd))
        back_parent_stat = os.fstat(back_parent_fd)
        if (back_parent_stat.st_dev, back_parent_stat.st_ino) != wt_identity:
            return None
        back_dot_git_fd = track(os.open(
            '.git', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0),
            dir_fd=back_parent_fd,
        ))
        back_dot_git_stat = os.fstat(back_dot_git_fd)
        if not stat.S_ISREG(back_dot_git_stat.st_mode) or (back_dot_git_stat.st_dev, back_dot_git_stat.st_ino) != dot_git_id:
            return None

        linked_common_fd = track(_walk_git_dir(commondir_line, start_fd=git_dir_fd))
        linked_common_stat = os.fstat(linked_common_fd)
        if (linked_common_stat.st_dev, linked_common_stat.st_ino) != (common_stat.st_dev, common_stat.st_ino):
            return None

        # Verify linked worktree HEAD and common repo objects/, refs/ and HEAD (Git 2.43.0 is_git_directory).
        expected_ref = f'refs/heads/{expected_branch}' if expected_branch is not None else None
        _validate_head_file(git_dir_fd, expected_ref=expected_ref)
        main_git_fd = track(os.open('.git', nofollow, dir_fd=main_fd))
        main_git_stat = os.fstat(main_git_fd)
        if (main_git_stat.st_dev, main_git_stat.st_ino) != (common_stat.st_dev, common_stat.st_ino):
            return None
        _validate_head_file(main_git_fd)
        track(os.open('objects', nofollow, dir_fd=common_fd))
        track(os.open('refs', nofollow, dir_fd=common_fd))

        # Confirm main matches expected_main (when provided) and <wt> lives directly under <main>-wt.
        main_real = str(main_path)
        if expected_main is not None and _canon(expected_main) != main_real:
            return None
        expected_base = Path(main_real).parent / (Path(main_real).name + '-wt')
        expected_base_fd = _open_dir_walk(expected_base)
        if expected_base_fd is None:
            return None
        track(expected_base_fd)
        expected_base_stat = os.fstat(expected_base_fd)
        if (expected_base_stat.st_dev, expected_base_stat.st_ino) != (base_stat.st_dev, base_stat.st_ino):
            return None
        wt_real = str(expected_base / wt_p.name)
        wt_real_stat = os.lstat(wt_real)
        if (wt_real_stat.st_dev, wt_real_stat.st_ino) != wt_identity:
            return None
        return wt_real, main_real
    except (_Unsafe, OSError, ValueError):
        return None
    finally:
        for fd in reversed(fds):
            try:
                os.close(fd)
            except OSError:
                pass


# --- Read-only agy trust store readers with strict iterative RFC 8259 JSON parsers ---

def _file_key(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


def _read_regular_file_bytes(dir_fd, name, *, max_bytes, skip_dirs=False, return_key=False):
    """Read `name` under `dir_fd` without following symlinks.

    Refuses symlinks, non-regular files (or skips directories when `skip_dirs=True`), hard links,
    foreign owners, oversized files, and concurrent modifications during read.
    Returns raw bytes (or `(raw, file_key)` when `return_key=True`), None if missing (or skipped
    directory), or raises _Unsafe.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _Unsafe(f'Cannot safely open {name!r}: {exc}') from exc
    try:
        before = os.fstat(fd)
        if skip_dirs and stat.S_ISDIR(before.st_mode):
            os.close(fd)
            return None
        if not stat.S_ISREG(before.st_mode):
            raise _Unsafe(f'{name!r} is not a regular file')
        if before.st_nlink != 1:
            raise _Unsafe(f'{name!r} has {before.st_nlink} hard links')
        if before.st_uid != os.geteuid():
            raise _Unsafe(f'{name!r} is not owned by the current user')
        if before.st_size > max_bytes:
            raise _Unsafe(f'{name!r} exceeds maximum size ({before.st_size} > {max_bytes})')
        handle = os.fdopen(fd, 'rb')
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    with handle:
        raw = handle.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise _Unsafe(f'{name!r} exceeds maximum size ({max_bytes})')
        after = os.fstat(handle.fileno())
        key = _file_key(before)
        if key != _file_key(after):
            raise _Unsafe(f'{name!r} changed while reading')
        return (raw, key) if return_key else raw


def _read_settings_bytes(home):
    """Read <home>/.gemini/antigravity-cli/settings.json safely without following symlinks.

    Refuses symlinks at every path component, non-regular files, hard-linked files, foreign owners,
    oversized files, and concurrent modifications during read. Returns raw bytes or raises _Unsafe.
    """
    directory = _open_dir_walk(home, tail=('.gemini', 'antigravity-cli'))
    if directory is None:
        return None
    try:
        return _read_regular_file_bytes(directory, SETTINGS_NAME, max_bytes=MAX_SETTINGS_BYTES)
    finally:
        try:
            os.close(directory)
        except OSError:
            pass


def _skip_ws(text, pos, n):
    while pos < n and text[pos] in _JSON_WS:
        pos += 1
    return pos


def _scan_string(text, pos, n, *, strict_utf8=False):
    if pos >= n or text[pos] != '"':
        raise _Unsafe('Expected JSON string')
    i = pos + 1
    while i < n:
        ch = text[i]
        if ch == '"':
            end = i + 1
            try:
                decoded = json.loads(text[pos:end])
            except (ValueError, RecursionError) as exc:
                raise _Unsafe(f'Invalid JSON string: {exc}') from exc
            if not isinstance(decoded, str):
                raise _Unsafe('Expected JSON string')
            if strict_utf8:
                try:
                    decoded.encode('utf-8')
                except UnicodeEncodeError as exc:
                    raise _Unsafe('Unpaired Unicode surrogate in JSON string') from exc
            return end, decoded
        if ch == '\\':
            i += 1
            if i >= n:
                raise _Unsafe('Unterminated JSON escape')
            esc = text[i]
            if esc in '"\\/bfnrt':
                i += 1
            elif esc == 'u':
                if i + 4 >= n or any(c not in _HEX for c in text[i + 1:i + 5]):
                    raise _Unsafe('Invalid \\u escape in JSON string')
                i += 5
            else:
                raise _Unsafe('Invalid escape in JSON string')
        elif ord(ch) < 0x20:
            raise _Unsafe('Unescaped control character in JSON string')
        else:
            i += 1
    raise _Unsafe('Unterminated JSON string')


def _scan_number(text, pos, n):
    match = _JSON_NUM.match(text, pos)
    if match is None:
        raise _Unsafe('Invalid JSON number')
    end = match.end()
    if end < n and text[end] not in ' \t\n\r,]}':
        raise _Unsafe('Invalid character after JSON number')
    raw = text[pos:end]
    if '.' in raw or 'e' in raw or 'E' in raw:
        try:
            value = float(raw)
        except OverflowError as exc:
            raise _Unsafe('Overflowing JSON number') from exc
        if not math.isfinite(value):
            raise _Unsafe(f'Non-finite JSON number: {raw!r}')
    return end, raw


def _valid_proto_timestamp(value):
    """Validate RFC 3339 google.protobuf.Timestamp string per Go protojson well_known_types.go."""
    if not isinstance(value, str):
        return False
    match = _PROTO_TIMESTAMP_RE.fullmatch(value)
    if match is None:
        return False
    year, month, day, hour, minute, second = (int(match.group(i)) for i in range(1, 7))
    tz_raw = match.group(8)
    if tz_raw == 'Z':
        tz = timezone.utc
    else:
        sign = 1 if match.group(9) == '+' else -1
        oh, om = int(match.group(10)), int(match.group(11))
        if oh > 23 or om > 59:
            return False
        tz = timezone(timedelta(hours=sign * oh, minutes=sign * om))
    try:
        dt = datetime(year, month, day, hour, minute, second, tzinfo=tz)
        utc_dt = dt.astimezone(timezone.utc)
        return 1 <= utc_dt.year <= 9999
    except (ValueError, OverflowError):
        return False


def _valid_proto_enum_int(raw, valid_ints):
    if not isinstance(raw, str) or _JSON_INT.fullmatch(raw) is None:
        return False
    try:
        return int(raw) in valid_ints
    except ValueError:
        return False


def _scan_trusted_workspaces(text):
    """Validate strict RFC 8259 JSON iteratively (no recursion, max depth MAX_JSON_DEPTH) and return
    the top-level `trustedWorkspaces` list of strings, or None if absent or null. Refuses duplicate
    keys at every nesting depth, non-finite numbers, and non-list/non-string trustedWorkspaces values."""
    n = len(text)
    pos = _skip_ws(text, 0, n)
    if pos >= n or text[pos] != '{':
        raise _Unsafe('settings.json top level must be a JSON object')

    # Frame layouts:
    #   obj: ['obj', seen_keys, depth, state, cur_key]
    #   arr: ['arr', depth, state, items, track_items]
    stack = [['obj', set(), 1, 'start', None]]
    pos += 1
    trusted_items = None

    def finish_value(kind, payload):
        nonlocal trusted_items
        if not stack:
            return
        parent = stack[-1]
        if parent[0] == 'obj':
            if parent[3] != 'value':
                raise _Unsafe('Unexpected JSON value in object')
            if parent[2] == 1 and parent[4] == 'trustedWorkspaces':
                if kind == 'arr':
                    trusted_items = payload
                elif kind == 'null':
                    trusted_items = None
                else:
                    raise _Unsafe(f'settings.json trustedWorkspaces must be an array or null, got {kind}')
            parent[3] = 'comma'
            parent[4] = None
        else:
            if parent[2] not in ('start', 'value'):
                raise _Unsafe('Unexpected JSON value in array')
            if parent[4]:
                if kind != 'str':
                    raise _Unsafe(f'settings.json trustedWorkspaces entries must be strings, got {kind}')
                parent[3].append(payload)
            parent[2] = 'comma'

    while stack:
        pos = _skip_ws(text, pos, n)
        if pos >= n:
            raise _Unsafe('Unexpected end of JSON')
        frame = stack[-1]
        ch = text[pos]

        if frame[0] == 'obj':
            state = frame[3]
            if state == 'start' and ch == '}':
                stack.pop()
                finish_value('obj', None)
                pos += 1
                continue
            if state == 'comma':
                if ch == '}':
                    stack.pop()
                    finish_value('obj', None)
                    pos += 1
                    continue
                if ch == ',':
                    frame[3] = 'key'
                    pos += 1
                    continue
                raise _Unsafe('Expected "," or "}" in JSON object')
            if state in ('start', 'key'):
                if ch != '"':
                    raise _Unsafe('Expected string key in JSON object')
                end, key = _scan_string(text, pos, n)
                if key in frame[1]:
                    raise _Unsafe(f'Duplicate JSON key: {key!r}')
                frame[1].add(key)
                frame[4] = key
                frame[3] = 'colon'
                pos = end
                continue
            if state == 'colon':
                if ch != ':':
                    raise _Unsafe('Expected ":" in JSON object')
                frame[3] = 'value'
                pos += 1
                continue
        else:
            state = frame[2]
            if state == 'start' and ch == ']':
                stack.pop()
                finish_value('arr', frame[3] if frame[4] else None)
                pos += 1
                continue
            if state == 'comma':
                if ch == ']':
                    stack.pop()
                    finish_value('arr', frame[3] if frame[4] else None)
                    pos += 1
                    continue
                if ch == ',':
                    frame[2] = 'value'
                    pos += 1
                    continue
                raise _Unsafe('Expected "," or "]" in JSON array')

        if ch == '{':
            if len(stack) >= MAX_JSON_DEPTH:
                raise _Unsafe('JSON nesting too deep')
            stack.append(['obj', set(), len(stack) + 1, 'start', None])
            pos += 1
        elif ch == '[':
            if len(stack) >= MAX_JSON_DEPTH:
                raise _Unsafe('JSON nesting too deep')
            track = (frame[0] == 'obj' and frame[2] == 1 and frame[4] == 'trustedWorkspaces')
            stack.append(['arr', len(stack) + 1, 'start', [] if track else None, track])
            pos += 1
        elif ch == '"':
            end, decoded = _scan_string(text, pos, n, strict_utf8=True)
            finish_value('str', decoded)
            pos = end
        elif ch == '-' or ('0' <= ch <= '9'):
            end, _ = _scan_number(text, pos, n)
            finish_value('num', None)
            pos = end
        elif text.startswith('true', pos) and (pos + 4 == n or text[pos + 4] in ' \t\n\r,]}'):
            finish_value('bool', None)
            pos += 4
        elif text.startswith('false', pos) and (pos + 5 == n or text[pos + 5] in ' \t\n\r,]}'):
            finish_value('bool', None)
            pos += 5
        elif text.startswith('null', pos) and (pos + 4 == n or text[pos + 4] in ' \t\n\r,]}'):
            finish_value('null', None)
            pos += 4
        else:
            raise _Unsafe(f'Unexpected JSON token at offset {pos}')

    pos = _skip_ws(text, pos, n)
    if pos != n:
        raise _Unsafe('Trailing characters after JSON object')
    return trusted_items


def _scan_project_folder_uris(text, filename):
    """Validate an agy 1.5.30 `exa.project_pb.Project` JSON file iteratively (no recursion, max depth
    MAX_JSON_DEPTH) against the complete transitive protobuf schema and extract all resource
    `folderUri` / `gitFolder.folderUri` values from `projectResources.resources`.

    Refuses duplicate keys, non-finite numbers, any unrecognized field at any nesting depth,
    conflicting camelCase/snake_case protojson aliases, conflicting `Resource` oneof branches,
    invalid enums/timestamps, `null` inside repeated/map values, and any schema type mismatch.
    """
    n = len(text)
    pos = _skip_ws(text, 0, n)
    if pos >= n or text[pos] != '{':
        raise _Unsafe(f'{filename}: project top level must be a JSON object')

    # Frame layouts:
    #   msg: ['msg', seen_keys, depth, state, cur_spec, schema_name, seen_fields, active_oneofs, collect]
    #   map: ['map', seen_keys, depth, state, cur_key, val_schema]
    #   rep: ['rep', depth, state, elem_type, collect]
    stack = [['msg', set(), 1, 'start', None, 'Project', set(), set(), False]]
    pos += 1
    uris = []

    def check_scalar(field_type, kind, payload, label):
        if field_type == 'str':
            if kind != 'str':
                raise _Unsafe(f'{filename}: {label} must be a string, got {kind}')
        elif field_type == 'bool':
            if kind != 'bool':
                raise _Unsafe(f'{filename}: {label} must be a bool, got {kind}')
        elif field_type == 'timestamp':
            if kind != 'str' or not _valid_proto_timestamp(payload):
                raise _Unsafe(f'{filename}: {label} must be a valid RFC 3339 timestamp')
        elif field_type.startswith('enum:'):
            enum_name = field_type[5:]
            names, nums = _PROJECT_ENUMS[enum_name]
            if kind == 'str':
                if payload not in names:
                    raise _Unsafe(f'{filename}: {label} has invalid {enum_name} value {payload!r}')
            elif kind == 'num':
                if not _valid_proto_enum_int(payload, nums):
                    raise _Unsafe(f'{filename}: {label} has invalid {enum_name} number {payload!r}')
            else:
                raise _Unsafe(f'{filename}: {label} must be a {enum_name} enum, got {kind}')
        elif field_type.startswith(('msg:', 'map:')):
            if kind != 'obj':
                raise _Unsafe(f'{filename}: {label} must be a JSON object, got {kind}')
        elif field_type.startswith('rep:'):
            if kind != 'arr':
                raise _Unsafe(f'{filename}: {label} must be a JSON array, got {kind}')
        else:
            raise _Unsafe(f'{filename}: unsupported field type {field_type!r}')

    def finish_value(kind, payload):
        if not stack:
            return
        parent = stack[-1]
        if parent[0] == 'msg':
            if parent[3] != 'value':
                raise _Unsafe(f'{filename}: unexpected JSON value in {parent[5]}')
            canon_name, field_type, oneof_group = parent[4]
            if kind != 'null':
                if oneof_group is not None:
                    if oneof_group in parent[7]:
                        raise _Unsafe(f'{filename}: conflicting {parent[5]} oneof {oneof_group!r}')
                    parent[7].add(oneof_group)
                check_scalar(field_type, kind, payload, f'{parent[5]}.{canon_name}')
                if parent[8] and parent[5] in ('Resource', 'GitFolder') and canon_name == 'folder_uri' and payload:
                    uris.append(payload)
            parent[3] = 'comma'
            parent[4] = None
        elif parent[0] == 'map':
            if parent[3] != 'value':
                raise _Unsafe(f'{filename}: unexpected JSON value in map')
            if kind != 'obj':
                raise _Unsafe(f'{filename}: map value for {parent[4]!r} must be a non-null {parent[5]} object, got {kind}')
            parent[3] = 'comma'
            parent[4] = None
        else:
            if parent[2] not in ('start', 'value'):
                raise _Unsafe(f'{filename}: unexpected JSON value in array')
            elem_type = parent[3]
            if kind == 'null':
                raise _Unsafe(f'{filename}: repeated {elem_type} cannot contain null')
            check_scalar(elem_type, kind, payload, f'repeated {elem_type}')
            parent[2] = 'comma'

    while stack:
        pos = _skip_ws(text, pos, n)
        if pos >= n:
            raise _Unsafe(f'{filename}: unexpected end of JSON')
        frame = stack[-1]
        ch = text[pos]

        if frame[0] in ('msg', 'map'):
            state = frame[3]
            if state == 'start' and ch == '}':
                stack.pop()
                finish_value('obj', None)
                pos += 1
                continue
            if state == 'comma':
                if ch == '}':
                    stack.pop()
                    finish_value('obj', None)
                    pos += 1
                    continue
                if ch == ',':
                    frame[3] = 'key'
                    pos += 1
                    continue
                raise _Unsafe(f'{filename}: expected "," or "}}" in JSON object')
            if state in ('start', 'key'):
                if ch != '"':
                    raise _Unsafe(f'{filename}: expected string key in JSON object')
                end, key = _scan_string(text, pos, n, strict_utf8=True)
                if key in frame[1]:
                    raise _Unsafe(f'{filename}: duplicate JSON key {key!r}')
                frame[1].add(key)
                if frame[0] == 'msg':
                    spec = _PROJECT_SCHEMA[frame[5]].get(key)
                    if spec is None:
                        raise _Unsafe(f'{filename}: unrecognized field {frame[5]}.{key!r}')
                    canon_name = spec[0]
                    if canon_name in frame[6]:
                        raise _Unsafe(f'{filename}: conflicting {frame[5]} alias key {key!r}')
                    frame[6].add(canon_name)
                    frame[4] = spec
                else:
                    frame[4] = key
                frame[3] = 'colon'
                pos = end
                continue
            if state == 'colon':
                if ch != ':':
                    raise _Unsafe(f'{filename}: expected ":" in JSON object')
                frame[3] = 'value'
                pos += 1
                continue
        else:
            state = frame[2]
            if state == 'start' and ch == ']':
                stack.pop()
                finish_value('arr', None)
                pos += 1
                continue
            if state == 'comma':
                if ch == ']':
                    stack.pop()
                    finish_value('arr', None)
                    pos += 1
                    continue
                if ch == ',':
                    frame[2] = 'value'
                    pos += 1
                    continue
                raise _Unsafe(f'{filename}: expected "," or "]" in JSON array')

        if ch == '{':
            if len(stack) >= MAX_JSON_DEPTH:
                raise _Unsafe(f'{filename}: JSON nesting too deep')
            if frame[0] == 'msg':
                canon_name, field_type, _ = frame[4]
                if field_type.startswith('msg:'):
                    child_schema = field_type[4:]
                    child_collect = (
                        (frame[5] == 'Project' and canon_name == 'project_resources')
                        or (frame[8] and frame[5] == 'Resource' and canon_name == 'git_folder')
                    )
                    stack.append(['msg', set(), len(stack) + 1, 'start', None, child_schema, set(), set(), child_collect])
                elif field_type.startswith('map:'):
                    stack.append(['map', set(), len(stack) + 1, 'start', None, field_type[4:]])
                else:
                    raise _Unsafe(f'{filename}: {frame[5]}.{canon_name} expected {field_type}, got obj')
            elif frame[0] == 'map':
                stack.append(['msg', set(), len(stack) + 1, 'start', None, frame[5], set(), set(), False])
            else:
                elem_type = frame[3]
                if not elem_type.startswith('msg:'):
                    raise _Unsafe(f'{filename}: repeated {elem_type} cannot contain object')
                stack.append(['msg', set(), len(stack) + 1, 'start', None, elem_type[4:], set(), set(), frame[4]])
            pos += 1
        elif ch == '[':
            if len(stack) >= MAX_JSON_DEPTH:
                raise _Unsafe(f'{filename}: JSON nesting too deep')
            if frame[0] == 'msg':
                canon_name, field_type, _ = frame[4]
                if not field_type.startswith('rep:'):
                    raise _Unsafe(f'{filename}: {frame[5]}.{canon_name} expected {field_type}, got arr')
                arr_collect = (frame[8] and frame[5] == 'Resources' and canon_name == 'resources')
                stack.append(['rep', len(stack) + 1, 'start', field_type[4:], arr_collect])
            else:
                raise _Unsafe(f'{filename}: unexpected nested JSON array')
            pos += 1
        elif ch == '"':
            end, decoded = _scan_string(text, pos, n, strict_utf8=True)
            finish_value('str', decoded)
            pos = end
        elif ch == '-' or ('0' <= ch <= '9'):
            end, raw_num = _scan_number(text, pos, n)
            finish_value('num', raw_num)
            pos = end
        elif text.startswith('true', pos) and (pos + 4 == n or text[pos + 4] in ' \t\n\r,]}'):
            finish_value('bool', True)
            pos += 4
        elif text.startswith('false', pos) and (pos + 5 == n or text[pos + 5] in ' \t\n\r,]}'):
            finish_value('bool', False)
            pos += 5
        elif text.startswith('null', pos) and (pos + 4 == n or text[pos + 4] in ' \t\n\r,]}'):
            finish_value('null', None)
            pos += 4
        else:
            raise _Unsafe(f'{filename}: unexpected JSON token at offset {pos}')

    pos = _skip_ws(text, pos, n)
    if pos != n:
        raise _Unsafe(f'{filename}: trailing characters after JSON object')
    return uris


def _project_uri_matches(uri, main_real):
    """Match a Project resource folderUri against canonical POSIX `main_real` like agy 1.5.30
    project.HasResource + types.WorkspaceURIEqualsPath, failing closed on ambiguous URIs."""
    if not isinstance(uri, str) or not uri or not isinstance(main_real, str) or not main_real.startswith('/'):
        return False
    # Fast path in agy 1.5.30 project.HasResource: exact byte match against "file://" + targetPath.
    if uri == 'file://' + main_real:
        return True
    # General path: file:/// URI with empty host, no userinfo, no '?'/'#'/'\\', valid %XX UTF-8.
    if not uri.startswith('file:///'):
        return False
    if '?' in uri or '#' in uri or '\\' in uri:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in uri):
        return False
    raw_path = uri[len('file://'):]
    out = bytearray()
    i = 0
    n = len(raw_path)
    while i < n:
        ch = raw_path[i]
        if ch == '%':
            if i + 2 >= n or raw_path[i + 1] not in _HEX or raw_path[i + 2] not in _HEX:
                return False
            byte_val = int(raw_path[i + 1:i + 3], 16)
            # Refuse encoded NUL, '/', or '\\' to prevent path-separator smuggling.
            if byte_val in (0x00, 0x2f, 0x5c):
                return False
            out.append(byte_val)
            i += 3
        else:
            out.extend(ch.encode('utf-8'))
            i += 1
    try:
        decoded = out.decode('utf-8')
    except UnicodeDecodeError:
        return False
    if not decoded.startswith('/') or '\0' in decoded or '\\' in decoded:
        return False
    # agy 1.5.30 types.URIToLocalPath strips leading '/' from '/<char>:/...' (Windows drive paths).
    if len(decoded) >= 3 and decoded[2] == ':':
        return False
    # Allow at most one trailing slash (agy's normalizeForAncestry strips trailing '/'),
    # while refusing '//', '.' or '..' segments.
    if len(decoded) > 1 and decoded.endswith('/'):
        decoded = decoded[:-1]
    if '//' in decoded:
        return False
    parts = decoded.split('/')[1:]
    if any(part in ('', '.', '..') for part in parts):
        return False
    return decoded == main_real


def _settings_trusts_main(home, main_real):
    """True when <home>/.gemini/antigravity-cli/settings.json lists `main_real` in trustedWorkspaces.
    Raises _Unsafe on any safety, JSON, or schema failure."""
    raw = _read_settings_bytes(home)
    if raw is None:
        return False
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise _Unsafe('settings.json is not valid UTF-8') from exc
    trusted = _scan_trusted_workspaces(text)
    if not isinstance(trusted, list):
        return False
    return any(isinstance(entry, str) and entry == main_real for entry in trusted)


def _projects_trust_main(home, main_real):
    """Return the verified absolute agy executable path when the installed agy is a verified
    version and <home>/.gemini/config/projects/*.json contains a valid `exa.project_pb.Project`
    whose `projectResources.resources` folderUri or gitFolder.folderUri matches `main_real`,
    or None when no project trusts `main_real`.

    Caps directory enumeration and aggregate JSON volume, validates every `.json` file in the
    directory (skipping subdirectories like agy does), re-opens and re-validates the `projects/`
    directory identity and matching project file(s) after the scan, then re-checks the current
    `projects/` pathname identity after all rereads. Raises _Unsafe on any unverified agy version,
    symlink, hardlink, foreign owner, corrupt JSON, schema mismatch, or concurrent modification.
    """
    projects_fd = _open_dir_walk(home, tail=PROJECTS_TAIL)
    if projects_fd is None:
        return None
    reopened_fd = None
    final_dir_fd = None
    try:
        dir_info = os.fstat(projects_fd)
        if dir_info.st_uid != os.geteuid():
            raise _Unsafe('projects directory is not owned by the current user')
        if dir_info.st_nlink <= 0:
            raise _Unsafe('projects directory is unlinked')
        projects_dir_id = (dir_info.st_dev, dir_info.st_ino)

        # Gate project-derived trust on an explicitly verified agy executable and version.
        exe_path, version = _verified_agy_executable()
        if version not in VERIFIED_AGY_VERSIONS:
            raise _Unsafe(f'project-derived trust requires a verified agy version (found {version!r})')
        if not exe_path:
            raise _Unsafe('project-derived trust requires a verified absolute agy executable')
        if not _is_recognized_agy_binary(exe_path):
            raise _Unsafe(
                f'project-derived trust requires a recognized Antigravity executable name '
                f'(resolved {os.path.basename(exe_path)!r})'
            )

        json_names = []
        seen_entries = 0
        try:
            with os.scandir(projects_fd) as entries:
                for entry in entries:
                    seen_entries += 1
                    if seen_entries > MAX_PROJECT_DIR_ENTRIES:
                        raise _Unsafe(
                            f'Too many entries in projects directory (> {MAX_PROJECT_DIR_ENTRIES})'
                        )
                    if entry.name.endswith('.json'):
                        json_names.append(entry.name)
                        if len(json_names) > MAX_PROJECT_FILES:
                            raise _Unsafe(f'Too many project files (> {MAX_PROJECT_FILES})')
        except _Unsafe:
            raise
        except OSError as exc:
            raise _Unsafe(f'Cannot list projects directory: {exc}') from exc
        json_names.sort()

        total_bytes = 0
        matched_files = []
        for name in json_names:
            loaded = _read_regular_file_bytes(
                projects_fd, name, max_bytes=MAX_PROJECT_JSON_BYTES, skip_dirs=True, return_key=True,
            )
            if loaded is None:
                continue
            raw, file_key = loaded
            total_bytes += len(raw)
            if total_bytes > MAX_PROJECTS_TOTAL_BYTES:
                raise _Unsafe(
                    f'Projects directory exceeds aggregate size limit ({total_bytes} > {MAX_PROJECTS_TOTAL_BYTES})'
                )
            try:
                text = raw.decode('utf-8')
            except UnicodeDecodeError as exc:
                raise _Unsafe(f'Project file {name!r} is not valid UTF-8') from exc
            uris = _scan_project_folder_uris(text, name)
            if any(_project_uri_matches(uri, main_real) for uri in uris):
                matched_files.append((name, file_key))
        if not matched_files:
            return None

        # Post-scan re-validation while still holding projects_fd (preventing inode reuse):
        # re-open projects/ fresh and verify directory identity and every matching project file.
        reopened_fd = _open_dir_walk(home, tail=PROJECTS_TAIL)
        if reopened_fd is None:
            raise _Unsafe('projects directory disappeared during scan')
        reopened_info = os.fstat(reopened_fd)
        if reopened_info.st_uid != os.geteuid():
            raise _Unsafe('projects directory owner changed during scan')
        if reopened_info.st_nlink <= 0 or (reopened_info.st_dev, reopened_info.st_ino) != projects_dir_id:
            raise _Unsafe('projects directory identity changed during scan')
        for name, first_key in matched_files:
            reloaded = _read_regular_file_bytes(
                reopened_fd, name, max_bytes=MAX_PROJECT_JSON_BYTES, skip_dirs=False, return_key=True,
            )
            if reloaded is None:
                raise _Unsafe(f'Matching project file {name!r} disappeared during scan')
            raw2, second_key = reloaded
            if second_key != first_key:
                raise _Unsafe(f'Matching project file {name!r} changed during scan')
            try:
                text2 = raw2.decode('utf-8')
            except UnicodeDecodeError as exc:
                raise _Unsafe(f'Matching project file {name!r} is no longer valid UTF-8') from exc
            uris2 = _scan_project_folder_uris(text2, name)
            if not any(_project_uri_matches(uri, main_real) for uri in uris2):
                raise _Unsafe(f'Matching project file {name!r} no longer trusts main checkout')

        # Re-check the current projects/ pathname identity AFTER all matching-file rereads.
        final_dir_fd = _open_dir_walk(home, tail=PROJECTS_TAIL)
        if final_dir_fd is None:
            raise _Unsafe('projects directory disappeared after reread')
        final_dir_info = os.fstat(final_dir_fd)
        if final_dir_info.st_uid != os.geteuid():
            raise _Unsafe('projects directory owner changed after reread')
        if final_dir_info.st_nlink <= 0 or (final_dir_info.st_dev, final_dir_info.st_ino) != projects_dir_id:
            raise _Unsafe('projects directory identity changed after reread')
        projects_path = os.path.join(os.fspath(home), *PROJECTS_TAIL)
        try:
            path_stat = os.lstat(projects_path)
        except OSError as exc:
            raise _Unsafe(f'projects directory pathname lstat failed after reread: {exc}') from exc
        if (not stat.S_ISDIR(path_stat.st_mode)
                or path_stat.st_uid != os.geteuid()
                or (path_stat.st_dev, path_stat.st_ino) != projects_dir_id):
            raise _Unsafe('projects directory pathname changed after reread')
        return exe_path
    finally:
        for fd in (final_dir_fd, reopened_fd, projects_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _main_is_trusted(home, main_real):
    """Return True (exact settings.json trust), the verified absolute agy executable path string
    (project-derived trust), or False when `home` does not trust `main_real`.
    Raises _Unsafe on any safety, JSON, schema, or version mismatch."""
    if _settings_trusts_main(home, main_real):
        return True
    exe_path = _projects_trust_main(home, main_real)
    return exe_path if exe_path else False


def _unpack_worktree(worktree, *, dir_fd=None, identity=None, expected_main=None, expected_branch=None):
    if isinstance(worktree, dict) and 'path' in worktree:
        wt_path = worktree['path']
        if dir_fd is None:
            dir_fd = getattr(worktree, 'dir_fd', None)
        if identity is None:
            identity = getattr(worktree, 'identity', None)
        if expected_main is None:
            expected_main = getattr(worktree, 'main', None)
        if expected_branch is None:
            expected_branch = worktree.get('branch')
    else:
        wt_path = worktree
    return wt_path, dir_fd, identity, expected_main, expected_branch


def verify_worktree(worktree, expected_wt=None, *, dir_fd=None, identity=None,
                    expected_main=None, expected_branch=None):
    """Re-verify the held worktree fd, identity, and Git linkage right before sending the launch command.

    Returns `(realpath(wt), realpath(main))` when valid (and matching `expected_wt` if given), else None.
    """
    try:
        wt_path, dir_fd, identity, expected_main, expected_branch = _unpack_worktree(
            worktree, dir_fd=dir_fd, identity=identity,
            expected_main=expected_main, expected_branch=expected_branch,
        )
        verified = _verify_linked_worktree(
            wt_path, dir_fd, identity, expected_main=expected_main, expected_branch=expected_branch,
        )
        if verified is None:
            return None
        if expected_wt is not None and verified[0] != expected_wt:
            return None
        return verified
    except Exception:  # noqa: BLE001 - fail closed on any doubt
        return None


def session_settings(worktree, *, credential=None, home=None, dir_fd=None, identity=None,
                     expected_main=None, expected_branch=None):
    """Return {'trustedWorkspaces': [realpath(wt)]} for a newly Tether-created linked worktree whose
    main checkout is trusted in the launch's agy home, or {} on any doubt. Never writes agy files.

    Re-checks the held worktree identity and Git linkage AFTER reading agy's trust stores, right before
    returning settings for the launch command.
    """
    try:
        wt_path, dir_fd, identity, expected_main, expected_branch = _unpack_worktree(
            worktree, dir_fd=dir_fd, identity=identity,
            expected_main=expected_main, expected_branch=expected_branch,
        )

        verified = _verify_linked_worktree(
            wt_path, dir_fd, identity, expected_main=expected_main, expected_branch=expected_branch,
        )
        if verified is None:
            return {}
        wt_real, main_real = verified

        target_home = home if home is not None else agy_home(credential)
        trusted = _main_is_trusted(target_home, main_real)
        if not trusted:
            return {}
        pinned_bin = trusted if isinstance(trusted, str) else None
        if pinned_bin is not None and (
            not os.path.isabs(pinned_bin)
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in pinned_bin)
            or not _is_recognized_agy_binary(pinned_bin)
        ):
            raise _Unsafe('project-derived trust binary path is invalid')

        # Final identity and Git linkage re-check right before building the launch command.
        again = _verify_linked_worktree(
            wt_path, dir_fd, identity, expected_main=expected_main, expected_branch=expected_branch,
        )
        if again != (wt_real, main_real):
            return {}
        return _SessionTrust({'trustedWorkspaces': [wt_real]}, agy_binary=pinned_bin)
    except _Unsafe as exc:
        _log_refusal(str(exc))
        return {}
    except Exception as exc:  # noqa: BLE001 - fail closed on any doubt; never abort launch
        _log_refusal(f'unexpected error: {exc}')
        return {}

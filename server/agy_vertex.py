"""Launch Antigravity with the Vertex test credential and its own HOME."""
from hashlib import sha256
import os
from pathlib import Path
import sys

# Isolated mode omits the script directory from sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import antigravity_provider as provider


def _reject_symlinks(home):
    """Refuse symlinks on existing ancestors of `home`, `home` itself, and its agy config folders."""
    if not home.is_absolute() or '..' in home.parts:
        raise OSError('Vertex home must be an absolute path without ".."')
    for candidate in (home, home / '.gemini', home / '.gemini/antigravity-cli'):
        if candidate.is_symlink():
            raise OSError('Vertex home path must not be a symlink')
    probe = home
    while not os.path.lexists(probe) and probe.parent != probe:
        probe = probe.parent
    nofollow = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    fd = os.open(probe.anchor, nofollow)
    try:
        for index, part in enumerate(probe.parts[1:]):
            flags = (os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_CLOEXEC', 0)
                     if sys.platform == 'darwin' and index == 0 and part in ('tmp', 'var')
                     else nofollow)
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def main(args):
    try:
        vertex = provider.vertex_env()
    except RuntimeError:
        print(provider.VERTEX_MISSING, file=sys.stderr)
        return 1
    if args == [provider.VERTEX_IDENTITY_ARG]:
        digest = sha256(os.fsencode(vertex['GOOGLE_APPLICATION_CREDENTIALS']) + b'\0'
                        + vertex['GOOGLE_CLOUD_PROJECT'].encode()).hexdigest()[:16]
        print(digest)
        return 0
    try:
        pinned_binary = None
        if args and args[0] == '--tether-agy-binary':
            if len(args) < 2 or not args[1]:
                raise ValueError('Missing value for --tether-agy-binary')
            candidate = Path(args[1])
            if (not candidate.is_absolute() or '..' in candidate.parts or candidate.is_symlink()
                    or not candidate.is_file() or not os.access(str(candidate), os.X_OK)):
                raise ValueError('Invalid --tether-agy-binary executable')
            pinned_binary = str(candidate)
            args = args[2:]
        binary = pinned_binary if pinned_binary is not None else provider.agy_binary()
        if not binary:
            raise OSError
        env = {name: value for name, value in os.environ.items()
               if name not in ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GOOGLE_GEMINI_BASE_URL', 'DBUS_SESSION_BUS_ADDRESS')
               and not name.startswith('AGY_')}
        home = provider.VERTEX_HOME
        _reject_symlinks(home)
        resolved = home.resolve()
        if (resolved in (provider.paths.HOME.resolve(), Path.home().resolve())
                or not (home / '.gemini/antigravity-cli').resolve().is_relative_to(resolved)):
            raise OSError
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        _reject_symlinks(home)
        env.update(vertex, HOME=str(home), AGY_CLI_DISABLE_AUTO_UPDATE='1', AGY_CLI_FORCE_FILE_TOKEN_STORAGE='1')
        # Keep Tether's non-credential context stores reachable from the Vertex home while HOME/XDG stay isolated.
        env.setdefault('MOBILE_TMUX_CONFIG', str(provider.paths.CONFIG))
        env.setdefault('TETHER_HOME', str(provider.paths.TETHER))
        env.setdefault('MOBILE_TMUX_CACHE', str(provider.paths.CACHE))
        env.setdefault('TETHER_AGY_HOOKS', str(provider.paths.agy_hooks()))
        for kind, path in (('CONFIG', '.config'), ('CACHE', '.cache'), ('DATA', '.local/share'), ('STATE', '.local/state')):
            folder = home / path
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            env[f'XDG_{kind}_HOME'] = str(folder)
        os.execve(binary, ['agy', *args], env)
    except (OSError, RuntimeError, ValueError):
        print('Could not start Antigravity with the Vertex test credential.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

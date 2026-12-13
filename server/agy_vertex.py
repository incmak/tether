"""Launch Antigravity with the Vertex test credential and its own HOME."""
from hashlib import sha256
import os
from pathlib import Path
import sys

# Isolated mode omits the script directory from sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import antigravity_provider as provider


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
        binary = provider.agy_binary()
        if not binary:
            raise OSError
        env = {name: value for name, value in os.environ.items()
               if name not in ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GOOGLE_GEMINI_BASE_URL', 'DBUS_SESSION_BUS_ADDRESS')
               and not name.startswith('AGY_')}
        home = provider.VERTEX_HOME.resolve()
        if (home in (provider.paths.HOME.resolve(), Path.home().resolve())
                or not (home / '.gemini/antigravity-cli').resolve().is_relative_to(home)):
            raise OSError
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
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

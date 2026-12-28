"""The Python that commands started by the server name, when the server itself runs on another one.

The service can run on a free-threaded Python, where background scans do not slow requests down (B1735). Hooks, tmux
commands and saved command lines must keep the system Python: agents run them later, and Claude Code allow rules and
hook trust match the exact path. The service sets TETHER_CHILD_PYTHON for that. server.py imports this module first,
because paths.py and others read sys.executable when they load.
"""
import os
import sys

# Read by the server's own Python at start. A tmux server or agent that the service starts must not inherit them.
CHILD_PYTHON = os.environ.pop('TETHER_CHILD_PYTHON', None)
os.environ.pop('PYTHON_THREAD_INHERIT_CONTEXT', None)
SERVER_PYTHON = sys.executable

if CHILD_PYTHON:
    if not (os.path.isabs(CHILD_PYTHON) and os.path.isfile(CHILD_PYTHON) and os.access(CHILD_PYTHON, os.X_OK)):
        raise SystemExit(f'TETHER_CHILD_PYTHON is not an absolute path to a Python: {CHILD_PYTHON}')
    sys.executable = CHILD_PYTHON


def described():
    """One start line for the log. A C extension that does not support free threading turns the lock back on."""
    lock = 'on' if getattr(sys, '_is_gil_enabled', lambda: True)() else 'off'
    context = ' (threads inherit context: set PYTHON_THREAD_INHERIT_CONTEXT=0)' if getattr(sys.flags, 'thread_inherit_context', 0) else ''
    return f'Server Python {sys.version.split()[0]} at {SERVER_PYTHON}, interpreter lock {lock}, child commands use {sys.executable}{context}'

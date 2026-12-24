"""One rule for a JSON store that exists but cannot be used: its content is never lost to the next write.

A missing file is an empty store. A store with damaged content is copied beside itself (NAME.bad-HASH) and then
counts as empty, so startup works. A store that cannot be read at all cannot be copied either: keep() raises OSError,
and the caller must not write.
"""
import hashlib
import os
from pathlib import Path
import sys
import tempfile


def keep(path, why):
    """Copy a damaged store beside itself, once per content. Call it before anything replaces the store."""
    path = Path(path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return  # nothing left to lose
    copy = path.with_name(f'{path.name}.bad-{hashlib.sha256(raw).hexdigest()[:12]}')
    if copy.exists():
        return
    fd, temporary = tempfile.mkstemp(prefix=copy.name + '.', dir=path.parent)  # mode 0600
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
        os.replace(temporary, copy)
    finally:
        Path(temporary).unlink(missing_ok=True)
    print(f'{path.name} is damaged ({why}). Tether starts it empty and keeps the old content in {copy.name}.',
          file=sys.stderr)

"""Validated settings for the urgent call planner."""
import json
import os
from pathlib import Path
import re
import tempfile
import threading

import paths
from urgent_call import DEFAULT_SETTINGS

SAVE_LOCK = threading.Lock()
CLOCK_TIME = re.compile(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]')


def _valid_time(value):
    return isinstance(value, str) and CLOCK_TIME.fullmatch(value) is not None


def load():
    settings = DEFAULT_SETTINGS.copy()
    try:
        data = json.loads(paths.URGENT_CALL_SETTINGS.read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):
        return settings
    if isinstance(data, dict):
        if data.get('mode') in ('on', 'daytime', 'off'):
            settings['mode'] = data['mode']
        times = {key: data[key] for key in ('day_start', 'day_end') if _valid_time(data.get(key))}
        merged = {**settings, **times}
        if merged['day_start'] < merged['day_end']:
            settings = merged
    return settings


def save(data):
    if not isinstance(data, dict) or data.keys() - DEFAULT_SETTINGS.keys():
        raise ValueError('Invalid urgent call settings.')
    with SAVE_LOCK:
        settings = {**load(), **data}
        if settings['mode'] not in ('on', 'daytime', 'off'):
            raise ValueError('Choose On, Daytime only, or Off.')
        start, end = settings['day_start'], settings['day_end']
        if not _valid_time(start) or not _valid_time(end) or start >= end:
            raise ValueError('Use HH:MM times with the start before the end.')
        write_private_json(paths.URGENT_CALL_SETTINGS, settings)
        return settings


def write_private_json(path, data):
    """Replace a private state file only after its new contents reach disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f'.{path.name}-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(data, out, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(name).unlink(missing_ok=True)

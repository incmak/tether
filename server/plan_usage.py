"""The last plan usage reply for each signed-in account."""
from datetime import datetime
import json
import math
import os
import re
import sys
import tempfile
import time

import paths
import saved_accounts

RETRY_AFTER = 60  # seconds before a failed check runs again; doubled for each further failure


def recheck_after(failures, max_age):
    """Seconds to wait after the last check. A failed check is not an answer, so it never counts as fresh for max_age."""
    return min(max_age, RETRY_AFTER * 2 ** (failures - 1)) if failures else max_age


def log_failure(agent, reason, failures, seconds):
    """One journal line per failed check. The reason can quote an agent, so it loses line breaks and email addresses."""
    reason = re.sub(r'\S+@\S+', '[email]', ' '.join(str(reason).split()))[:300]
    print(f'plan usage check failed: agent={agent} failures={failures} seconds={seconds:.1f} reason={reason}',
          file=sys.stderr, flush=True)


def save(agent, report):
    path = paths.CACHE / 'plan-usage' / f'{agent}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as stream:
            temporary = stream.name
            json.dump(report, stream, allow_nan=False)
        os.replace(temporary, path)
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)


def latest(agent):
    path = paths.CACHE / 'plan-usage' / f'{agent}.json'
    try:
        report = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(report, dict) or not isinstance(report.get('windows'), list):
        return None
    if any(not isinstance(window, dict) for window in report['windows']):
        return None
    stamp = report.get('reported_at')
    if type(stamp) in (int, float) and math.isfinite(stamp) and stamp >= saved_accounts.switched_at(agent):
        return report
    return None


def epoch(value):
    if type(value) in (int, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def headline(windows):
    if windows:
        index = next((i for i, window in enumerate(windows) if window.get('headline')), None)
        if index is None:
            index = max(range(len(windows)), key=lambda i: windows[i]['percent'])
        for i, window in enumerate(windows):
            window['headline'] = i == index
    return windows


def current_windows(windows, now=None):
    now = time.time() if now is None else now
    return [dict(window, percent=0, resets_at=None)
            if isinstance(window.get('resets_at'), (int, float)) and window['resets_at'] <= now
            else dict(window) for window in windows]

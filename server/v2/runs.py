"""Subagents, workflow agents, shells and monitors of a tab. Package P1."""
import re
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Literal

from v2 import codec
from v2.codec import Obj
from v2.types import Act, Json, Post, Run, Unsupported, WorkState
from v2.v1 import V1, Entry, records

AGENT = re.compile(r'wf_[\w-]+/agent-\w+')
ENDED = Unsupported('It has ended.')
STATES: Mapping[str, WorkState] = {'running': 'running', 'finished': 'done', 'failed': 'failed', 'stopped': 'stopped',
                                   'completed': 'done', 'killed': 'stopped'}


def runs(v1: V1, tab: Entry) -> tuple[Run, ...]:
    if tab.agent == 'shell' or not tab.transcript:
        return ()
    listed = v1.runs(tab)
    return (*(_agent(v1, tab, row) for row in listed.items('agents')), *(_task(tab, row) for row in listed.items('tasks')),
            *(_workflows(tab) if tab.agent == 'claude' else ()))


def transcript(v1: V1, tab: Entry, run: str) -> str:
    """The path of a run's own transcript."""
    if AGENT.fullmatch(run):
        return str(_session(tab) / 'subagents/workflows' / f'{run}.jsonl')
    return v1.worker_transcript(tab, run)


def _session(tab: Entry) -> Path:
    return Path(tab.transcript.removesuffix('.jsonl'))


def _agent(v1: V1, tab: Entry, row: Obj) -> Run:
    stop: Act = Post('/mobile/api/subagent-stop', {
        'session': tab.id, 'thread': tab.thread or None, 'holdEpoch': v1.epoch(tab), 'id': row.text('id')})
    return _run(tab, row, 'agent', stop if row.raw.get('can_stop') is not False else Unsupported('Stop it in the terminal.'))


def _task(tab: Entry, row: Obj) -> Run:
    body: dict[str, Json] = {'session': tab.id, 'thread': tab.thread or None, 'task': row.text('id')}
    return _run(tab, row, 'monitor' if row.text('kind') == 'monitor' else 'shell',
                Post('/mobile/api/stop-task', body) if tab.agent == 'claude' else Unsupported('Stop it in the terminal.'))


def _run(tab: Entry, row: Obj, what: Literal['agent', 'shell', 'monitor'], stop: Act) -> Run:
    state = STATES.get(row.text('state'), 'unknown')
    if state != 'running':
        stop = ENDED
    elif not tab.writable:
        stop = Unsupported('Tether cannot write to this tab.')
    return Run(row.text('id'), row.text('parent'), what, row.text('description') or row.text('command') or row.text('type'),
               row.text('model'), state, _time(row, 'started') or 0.0, _time(row, 'ended'), int(row.number('tokens') or 0), stop)


def _time(row: Obj, key: str) -> float | None:
    return codec.stamp(row.text(key)) if row.text(key) else row.number(key)


@lru_cache(4096)
def _parsed(path: str, changed: int) -> Obj:
    return codec.parse(Path(path).read_bytes())


def _json(path: Path) -> Obj:
    """The file, read again only when it changed. Empty when it does not exist."""
    try:
        return _parsed(str(path), path.stat().st_mtime_ns)
    except (FileNotFoundError, IsADirectoryError):          # '' is a folder: a tab without a registry file
        return Obj(None)


@lru_cache(64)
def _journal(path: str, size: int) -> tuple[Mapping[str, str], frozenset[str]]:
    """Agent id -> label of every started agent, and the agents that gave a result. The file only grows."""
    rows = [row for row, _ in records(path, 0, size)[0]]
    return ({row.text('agentId'): row.text('label') for row in rows if row.text('type') == 'started'},
            frozenset(row.text('agentId') for row in rows if row.text('type') == 'result'))


def _workflows(tab: Entry) -> tuple[Run, ...]:
    """v1 does not list them. Agents are shown for the workflows that run and for the newest one."""
    journals = sorted(((path.stat().st_mtime, path) for path in _session(tab).glob('subagents/workflows/wf_*/journal.jsonl')),
                      reverse=True)
    found: list[Run] = []
    for i, (changed, path) in enumerate(journals):
        flow = _workflow(tab, path, changed)
        found.append(flow)
        if i == 0 or flow.state == 'running':
            found.extend(_workers(path, flow))
    return tuple(found)


def _workflow(tab: Entry, journal: Path, changed: float) -> Run:
    id, stop = journal.parent.name, Unsupported('Stop the workflow in the terminal.')
    if (final := _json(_session(tab) / 'workflows' / f'{id}.json')).raw:
        since = (final.number('startTime') or 0.0) / 1000
        return Run(id, '', 'workflow', final.text('workflowName'), '', STATES.get(final.text('status'), 'unknown'), since,
                   since + (final.number('durationMs') or 0.0) / 1000, int(final.number('totalTokens') or 0), ENDED)
    script = next(_session(tab).glob(f'workflows/scripts/*-{id}.js'), None)
    title, since = (script.name.removesuffix(f'-{id}.js'), script.stat().st_mtime) if script else ('Workflow', 0.0)
    # Only a workflow that ended writes the final file. One from an earlier Claude process can write nothing any more.
    if changed < (_json(Path(tab.registry)).number('startedAt') or 0.0) / 1000:
        return Run(id, '', 'workflow', title, '', 'stopped', since, changed, 0, ENDED)
    return Run(id, '', 'workflow', title, '', 'running', since, None, 0, stop)


def _workers(journal: Path, flow: Run) -> list[Run]:
    started, finished = _journal(str(journal), journal.stat().st_size)
    found: list[Run] = []
    for id, label in started.items():
        meta = journal.with_name(f'agent-{id}.meta.json')
        try:
            since, last = meta.stat().st_mtime, journal.with_name(f'agent-{id}.jsonl').stat().st_mtime
        except FileNotFoundError:           # the journal names an agent before its files exist
            continue
        state: WorkState = 'done' if id in finished else 'running' if flow.state == 'running' else 'stopped'
        found.append(Run(f'{flow.id}/agent-{id}', flow.id, 'agent', label or _json(meta).text('description'),
                         _json(meta).text('model'), state, since, None if state == 'running' else last, 0,
                         flow.stop if state == 'running' else ENDED))
    return found

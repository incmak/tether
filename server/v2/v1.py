"""Every use of v1. Other v2 files get typed values from here and import nothing from v1."""
import os
import sqlite3
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from typing import BinaryIO, Literal, Protocol

import agents
import answer_gate
import antigravity
import antigravity_models
import ask_bridge
import attention
import auth
import claude_hooks
import claude_probe
import codex_level
import codex_queue
import footer
import groups
import history
import injected_prompts
import live_usage
import model_picker
import paths
import sleep_state
import subagents
import terminal_input
import write_auth

from v2.codec import Obj
from v2.types import Action, Agent, Json, Known, Need, Post

FAULTS = (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, IndexError, subprocess.SubprocessError,
          sqlite3.Error, ask_bridge.LookupFailed, history.ConsumeError)
# The picker gave up before any key that chooses.
UNTOUCHED = (model_picker.ModelNotShown, terminal_input.DraftError, terminal_input.ConversationChanged)
# Keys were pressed and no proof came, or the text is still in the input box.
UNSURE = (terminal_input.UnconfirmedDelivery, terminal_input.DraftUnverified, model_picker.ModelSetUnsettled)
REFUSALS = (ask_bridge.Conflict, write_auth.StaleTarget, write_auth.ConfirmError)   # plain Exceptions: not in FAULTS
CONFIG = Path(paths.CONFIG)         # ui-choice.json lives here
UI = Path(__file__).resolve().parents[2] / 'ui/dist-v2'
AGENTS: Mapping[str, tuple[Agent, str]] = {
    'claude': ('claude', 'Claude'), 'codex': ('codex', 'Codex'), 'antigravity': ('antigravity', 'Antigravity')}


@dataclass(frozen=True, slots=True)
class Ports:                        # server.py builds one record of its own functions: v2 never imports server
    sessions: Callable[[], Sequence[object]]
    choose: Callable[[str], object]                 # choose(pane, allow_stale=False)
    shared_status: Callable[[object], object]
    fresh_status: Callable[[object], object]
    tab_folder: Callable[[object], object]
    left_text: Callable[[object, object], object]   # _settled_input_draft(config, state, subprocess.run)
    screen_write: Callable[[object, object], AbstractContextManager[object]]
    check_tab_write: Callable[[object, object], None]
    submit: Callable[[str, object], object]         # submit_locked(text, config, user=True, exact=True)
    send_lock: AbstractContextManager[object]
    watch: Callable[[str, int], None]               # watch(pane, 1) when a chat opens, -1 when it closes


@dataclass(frozen=True, slots=True)
class Entry:                        # one pane from v1's list. raw goes back to v1 functions and nowhere else
    id: str
    agent: Agent
    thread: str
    version: str
    account: str
    name: str
    icon: str
    project: str
    group: str                      # stack id; V1.group_names() gives the name
    order: int
    cwd: str
    channel: Literal['terminal', 'acp']
    slept: float                    # when the tab went to sleep; 0 = awake
    writable: bool
    busy: bool
    transcript: str
    registry: str
    raw: object


class Handler(Protocol):            # the parts of server.Handler that mount.py and choice.py use
    path: str
    command: str
    headers: Message
    rfile: BinaryIO
    wfile: BinaryIO
    close_connection: bool
    def deny(self) -> bool: ...
    def respond(self, status: int, body: object, content_type: str = ..., cache: str = ...,
                headers: Mapping[str, str] | None = ...) -> None: ...
    def send_response(self, code: int) -> None: ...
    def send_header(self, keyword: str, value: str) -> None: ...
    def end_headers(self) -> None: ...


def same_origin(web: Handler) -> bool:
    """False when Origin is missing."""
    return bool(auth.same_origin(web.headers.get('Origin', ''), web.headers.get('Host', '')))


def agent_refused(web: Handler, path: str) -> bool:
    """True = answer_gate answered already: agents may not use this route."""
    return bool(answer_gate.early(path) and answer_gate.gate(web, path=path))


def delivered(text: str) -> str:
    """The words of a message that Tether typed: its last line is a delivery id. '' = Mak, or another program, wrote it."""
    return str(injected_prompts.strip_delivery_id(text)).strip() if injected_prompts.has_delivery_id(text) else ''


def need(ask: Obj, thread: str) -> Need:
    """`thread` = the tab's own: v1 compares it, and an alert can have none."""
    later = ask.obj('later')
    target: dict[str, Json] = {'session': ask.text('pane'), 'thread': thread or None, 'ask': ask.text('id')}

    def act(label: str, tone: Literal['main', 'plain'], name: str, more: Mapping[str, Json]) -> Action:
        return Action(label, tone, Post(f'/mobile/api/attention/{name}', {**target, **more}))
    acts = (
        act('Back to the queue', 'main', 'back', {'entry': later.text('entry')} if later.text('entry') else {}),
        act('Handled', 'plain', 'handled', {}),
    ) if later.raw else (
        act('Handled', 'main', 'handled', {}),
        act('Tomorrow', 'plain', 'snooze', {}),
        act('Later', 'plain', 'later', {}),
    )
    return Need(ask.text('id'), ask.text('next'), ask.number('since') or 0.0, ask.flag('urgent'), ask.flag('opened'), bool(later.raw), acts)


def entry(order: int, raw: object) -> Entry:
    row = Obj(sleep_state.read_entry(raw))      # a sleeping pane keeps its agent, thread and transcript under `sleeping`
    agent, label = AGENTS.get(row.text('agent'), ('shell', 'Shell'))
    other = agent == 'shell' or row.has('codex_profile')            # `codex -p foundry` does not use the plan
    path = str(row.raw.get('transcript') or '')
    if agent == 'antigravity' and path:         # transcript.jsonl cuts long text, transcript_full.jsonl keeps it whole
        path = str(antigravity.full_log(path))
    return Entry(
        id=row.text('id'), agent=agent, thread=row.text('thread'),
        version='' if agent == 'shell' else str(terminal_input._agent_version(raw) or ''),
        account='' if other else agent, name=row.text('pane_name') or row.text('agent_name') or label, icon=row.text('pane_icon'),
        project=row.text('tmux_session'), group=row.text('group'), order=order, cwd=row.text('cwd'),
        channel='acp' if row.text('agent_channel') == 'acp' else 'terminal',
        slept=row.number('slept_at') or 0.0, writable=row.flag('writable'), busy=row.flag('busy'),
        transcript=path, registry=str(row.raw.get('registry') or ''), raw=raw)


class Cursor:
    """Reads the new whole records of one transcript. The first partial line after `start` is not JSON and is skipped."""
    def __init__(self, path: str, tail: int) -> None:
        info = os.stat(path)
        self.path, self._file = path, (info.st_dev, info.st_ino)
        self.start = self.offset = max(0, info.st_size - tail)

    def read(self) -> list[tuple[Obj, int]] | None:
        """(record, byte offset) of each new record. None = another file or a shorter one: make a new Cursor."""
        info = os.stat(self.path)
        if (info.st_dev, info.st_ino) != self._file or info.st_size < self.offset:
            return None
        if info.st_size == self.offset:
            return []
        found, self.offset = records(self.path, self.offset, info.st_size)
        return found


def records(path: str, start: int, end: int) -> tuple[list[tuple[Obj, int]], int]:
    """The whole records between two offsets, and the offset after the last one."""
    found: list[tuple[Obj, int]] = []
    with open(path, 'rb') as stream:
        for offset, record, complete, length in history.records(stream, start, end):
            if not complete:
                break
            start = offset + length
            if record is not None:
                found.append((Obj(record), offset))
    return found, start


class V1:
    def __init__(self, ports: Ports) -> None:
        self._ports = ports
        self.picked: dict[str, Known[str]] = {}     # by thread: the proven effort, which Claude's receipt can leave out

    def entries(self) -> tuple[Entry, ...]:
        return tuple(entry(order, raw) for order, raw in enumerate(self._ports.sessions()))

    def entry(self, pane: str) -> Entry:
        """At most one second old. ValueError when the tab has ended."""
        return entry(0, self._ports.choose(pane))

    def folder(self, tab: Entry) -> str:
        return str(self._ports.tab_folder(tab.raw) or '')

    def card(self, tab: Entry) -> Obj:
        return Obj(self._ports.shared_status(tab.raw))

    def target(self, tab: Entry) -> dict[str, Json]:
        """The tab and chat that a write belongs to. Only a Claude tab has a hold epoch: v1 refuses one for another agent."""
        hold: dict[str, Json] = {'holdEpoch': str(ask_bridge.pending.sample_epoch(tab.raw))} if tab.agent == 'claude' else {}
        return {'session': tab.id, 'thread': tab.thread or None, **hold}

    def group_names(self) -> Mapping[str, str]:
        found, _ = groups.list_layouts(subprocess.run)
        return {Obj(row).text('id'): Obj(row).text('name') for rows in found.values() for row in rows}

    def needs(self) -> Mapping[tuple[str, str], Obj]:
        """The open "Needs you" asks by pane and thread, also those in Later. An alert without a thread stands under ''."""
        asks = [*map(Obj, attention.STORE.waiting()), *map(Obj, attention.STORE.later_asks())]
        return {(ask.text('pane'), ask.text('thread')): ask for ask in asks}

    def capture(self, tab: Entry, styled: bool) -> str:
        return str(terminal_input.capture(tab.raw, subprocess.run, styled=styled))

    def left_text(self, tab: Entry, card: Obj) -> Obj:
        """{text, token} after two equal reads 2 s apart, else empty."""
        return Obj(self._ports.left_text(tab.raw, card.raw))

    @contextmanager
    def watching(self, pane: str) -> Iterator[None]:
        """While a stream shows this tab, v1 sends no push for it."""
        if not pane:
            yield
            return
        self._ports.watch(pane, 1)
        try:
            yield
        finally:
            self._ports.watch(pane, -1)

    def claude_busy(self, tab: Entry, registry: Obj) -> bool:
        return bool(claude_hooks.claude_busy(tab.raw, registry.raw))

    def hook_state(self, thread: str) -> Obj:
        return Obj(claude_hooks.read_state(thread))

    def metrics(self, thread: str) -> Obj:
        return Obj(agents.claude_metrics(thread))

    def claude_mode(self, styled: str) -> str:
        """default | accept | plan | auto | bypass, or '' when the footer does not prove one."""
        screen = Obj(footer.mode_screen(styled))
        return '' if screen.has('mode_problem') else str(footer.MODE_LABELS.get(screen.text('mode'), ''))

    def codex_live(self, tab: Entry) -> Obj | None:
        live = claude_hooks.codex_live(tab.raw)
        return None if live is None else Obj(live)

    def codex_queue(self, tab: Entry, screen: str) -> tuple[Obj, ...] | None:
        rows = codex_queue.for_chat(tab.raw, screen)
        return None if rows is None else tuple(Obj(row) for row in rows)

    def agy_report(self, tab: Entry) -> Obj:
        return Obj(antigravity.current_report(tab.raw))

    def agy_mode(self, tab: Entry, styled: str) -> str:
        return Obj(footer.antigravity_mode_screen(styled)).text('mode') or str(antigravity.active_mode(tab.raw) or '')

    def models(self, agent: Agent) -> tuple[Obj, ...]:
        """The agent's own list. Claude blocks 2 to 30 s, the others answer from v1's worker. RuntimeError = no list, and why."""
        match agent:
            case 'claude':
                asked = [{'subtype': 'initialize'}, {'subtype': 'list_models'}]
                rows = Obj(claude_probe.ask(None, asked, 30)['list_models']).items('models')
            case 'codex':
                rows = tuple(Obj(row) for row in codex_level.models())
            case 'antigravity':
                found, loading, error = antigravity_models.state_info()
                if not found:
                    raise RuntimeError('Reading the model list' if loading else error or 'agy gave no model list')
                rows = tuple(Obj(row) for row in found)
            case 'shell':
                rows = ()
        if not rows:
            raise RuntimeError('The agent gave an empty model list')
        return rows

    def usage(self, agent: Agent, max_age: float) -> Obj:
        """v1's shared check: {report: {windows, reported_at} | None, error: str | None}. Blocks up to 30 s when it is due."""
        match agent:
            case 'claude':
                return Obj(claude_probe.check_usage(max_age))
            case 'codex':
                return Obj(live_usage.check(max_age))
            case 'antigravity':
                return Obj(antigravity.check_gemini_usage(max_age))
            case 'shell':
                return Obj(None)

    def runs(self, tab: Entry) -> Obj:
        return Obj(subagents.listing(tab.raw))

    def worker_transcript(self, tab: Entry, run: str) -> str:
        if tab.agent == 'codex':
            return str(subagents._codex_workers(tab.raw)[1][run][0])
        return str(subagents._path(tab.raw, run))

    @contextmanager
    def writing(self, pane: str, thread: str, body: Mapping[str, Json]) -> Iterator[Entry]:
        """v1's checks and v1's lock around keys. body carries holdEpoch. The tab is read and checked inside the lock."""
        with self._ports.send_lock:
            tab = self.entry(pane)
            if tab.thread != thread:
                raise RuntimeError('This tab has a new conversation.')
            self._ports.check_tab_write(tab.raw, thread)
            with self._ports.screen_write(tab.raw, body):
                yield tab

    def idle(self, tab: Entry) -> bool:
        card = Obj(self._ports.fresh_status(tab.raw))
        return card.text('state') == 'Idle' and not card.has('approval') and not card.has('attention')

    def type_command(self, tab: Entry, text: str) -> None:
        try:
            self._ports.submit(text, tab.raw)
        except terminal_input.DraftUnverified as error:
            if error.pasted:
                raise
            raise RuntimeError(str(error)) from error           # refused before the text reached the box

    def pick_model(self, tab: Entry, name: str, effort: str) -> None:
        """Claude's picker, opened once: the row called `name`, for this session only."""
        model_picker.apply(tab.raw, '', effort or None, label=name)

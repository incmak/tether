"""Every value that v2 shows. scripts/v2_types.py writes ui/src/v2/types.ts from this file."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Generic, Literal, TypeAlias, TypeVar

Json: TypeAlias = 'str | int | float | bool | None | Sequence[Json] | Mapping[str, Json]'
T = TypeVar('T')
Agent = Literal['claude', 'codex', 'antigravity', 'shell']


@dataclass(frozen=True, slots=True)
class Known(Generic[T]):
    value: T
    at: float                       # when the source last gave this value, never when we last tried
    problem: str = ''               # why the newest check failed; '' = the newest check worked
    kind: Literal['known'] = 'known'


@dataclass(frozen=True, slots=True)
class Unknown:
    why: str
    since: float
    kind: Literal['unknown'] = 'unknown'


@dataclass(frozen=True, slots=True)
class Unsupported:
    why: str
    kind: Literal['unsupported'] = 'unsupported'


Fact: TypeAlias = Known[T] | Unknown | Unsupported


@dataclass(frozen=True, slots=True)
class Post:                         # a write the page may send now; the body already holds pane, thread and hold epoch
    path: str
    body: Mapping[str, Json]
    kind: Literal['post'] = 'post'


Act: TypeAlias = Post | Unsupported


@dataclass(frozen=True, slots=True)
class Action:
    label: str
    tone: Literal['main', 'plain']
    act: Act


@dataclass(frozen=True, slots=True)
class Pick:                         # approval, plan, menu: one tap answers
    id: str
    title: str
    text: str                       # the whole command or question
    actions: tuple[Action, ...]
    format: Literal['code', 'markdown'] = 'code'
    kind: Literal['pick'] = 'pick'


@dataclass(frozen=True, slots=True)
class Option:
    label: str
    text: str


@dataclass(frozen=True, slots=True)
class Question:
    header: str
    text: str
    multi: bool
    options: tuple[Option, ...]


@dataclass(frozen=True, slots=True)
class Form:                         # the page adds only `answers` to submit.body
    id: str
    title: str
    questions: tuple[Question, ...]
    submit: Post
    actions: tuple[Action, ...]
    kind: Literal['form'] = 'form'


@dataclass(frozen=True, slots=True)
class Look:                         # v2 cannot answer it: text and a terminal button
    id: str
    title: str
    text: str
    format: Literal['code', 'markdown'] = 'code'
    kind: Literal['look'] = 'look'


Prompt: TypeAlias = Pick | Form | Look


@dataclass(frozen=True, slots=True)
class Working:
    since: float
    kind: Literal['working'] = 'working'


@dataclass(frozen=True, slots=True)
class Waiting:
    since: float
    prompt: Prompt
    kind: Literal['waiting'] = 'waiting'


@dataclass(frozen=True, slots=True)
class Idle:
    since: float
    last: Literal['none', 'done', 'stopped', 'failed', 'limit', 'signed_out']
    detail: str = ''
    kind: Literal['idle'] = 'idle'


@dataclass(frozen=True, slots=True)
class Asleep:
    since: float
    wake: Act
    kind: Literal['asleep'] = 'asleep'


Turn: TypeAlias = Working | Waiting | Idle | Asleep | Unknown
WorkState = Literal['running', 'done', 'failed', 'denied', 'stopped', 'unknown']


@dataclass(frozen=True, slots=True)
class Run:                          # a subagent, workflow, shell or monitor
    id: str
    parent: str                     # another Run id or ''
    what: Literal['agent', 'workflow', 'shell', 'monitor']
    title: str
    model: str
    state: WorkState
    since: float
    ended: float | None
    tokens: int
    stop: Act


@dataclass(frozen=True, slots=True)
class Controls:
    model: Fact[str]                # Model.id; the page shows Model.name when the list has it
    effort: Fact[str]
    ultracode: Fact[bool]
    mode: Fact[str]                 # equals the label of one of `modes`, or a mode Tether can only show
    modes: tuple[Action, ...]
    scope: Literal['chat', 'saved']
    change: Act                     # the page adds `change: Change`


@dataclass(frozen=True, slots=True)
class Held:                         # text that waits: in the agent's queue, or left in the terminal input box
    where: Literal['queue', 'input']
    text: str
    actions: tuple[Action, ...]


@dataclass(frozen=True, slots=True)
class Context:
    used: int
    window: int


@dataclass(frozen=True, slots=True)
class Need:                         # v1's open "Needs you" ask for this conversation
    id: str
    text: str                       # one line: what the user should do
    since: float
    urgent: bool
    opened: bool                    # the user has seen it since it was asked
    later: bool                     # put aside: it waits in Later and does not count as "Needs you"
    acts: tuple[Action, ...]        # Handled, Tomorrow, Later, or the way back from Later


@dataclass(frozen=True, slots=True)
class Tab:
    id: str                         # tmux pane, '%12'
    thread: str                     # '' = v1 has no conversation id
    agent: Agent
    account: str                    # Account.id or ''
    name: str
    icon: str                       # a lucide icon name, svg-NAME of a drawn one, or '' = the agent's own
    project: str                    # tmux session name
    group: str                      # stack name or ''
    order: int                      # position in v1's list
    folder: str
    turn: Turn
    need: Need | None               # independent of the turn: a finished reply can still need the user
    controls: Controls
    context: Fact[Context]
    held: Fact[tuple[Held, ...]]
    runs: tuple[Run, ...]
    send: Act                       # the page adds `message` and `op_id`
    stop: Act


@dataclass(frozen=True, slots=True)
class Say:
    n: int                          # byte offset of the record: the order in the chat
    id: str                         # with images > 0 this is v1's image key
    at: float
    who: Literal['you', 'agent', 'other']
    name: str                       # who 'other' is, else ''
    text: str
    images: int
    kind: Literal['say'] = 'say'


@dataclass(frozen=True, slots=True)
class Think:
    n: int
    id: str
    at: float
    text: str
    kind: Literal['think'] = 'think'


@dataclass(frozen=True, slots=True)
class Tool:
    n: int
    id: str                         # the agent's call id
    at: float
    name: str
    title: str                      # the command, file or query, one line
    state: WorkState
    note: str                       # 'exit 1', the refusal reason, '+12 -3'
    ended: float | None
    run: str                        # Run.id that this call started, or ''
    call: int                       # byte offset of the call record, and of the result record (-1 = none yet):
    result: int                     # the page hands both back to the tool route to load the detail
    kind: Literal['tool'] = 'tool'


@dataclass(frozen=True, slots=True)
class Note:                         # 'unread' = a record type that v2 does not know
    n: int
    id: str
    at: float
    tone: Literal['plain', 'warn', 'error', 'unread']
    title: str
    text: str
    kind: Literal['note'] = 'note'


Item: TypeAlias = Say | Think | Tool | Note


@dataclass(frozen=True, slots=True)
class Detail:                       # the answer of the tool route
    input: str
    output: str                     # the last 64 KB
    format: Literal['text', 'diff']
    cut: bool
    images: int


@dataclass(frozen=True, slots=True)
class Model:
    id: str
    name: str
    efforts: tuple[str, ...]        # () = this model has no effort setting
    ultracode: bool                 # this model offers Ultracode (Claude: its levels include xhigh)
    blocked: str                    # the agent's reason why it cannot be picked, or ''


@dataclass(frozen=True, slots=True)
class Window:
    name: str
    used: float                     # percent, as the agent gave it
    resets_at: float | None
    model: str = ''                 # 'Fable' = it limits only the models of this family, '' = the whole account


@dataclass(frozen=True, slots=True)
class Account:
    id: str                         # 'claude' | 'codex' | 'antigravity'
    agent: Agent
    models: Fact[tuple[Model, ...]]
    usage: Fact[tuple[Window, ...]]


# What the page asks for.
@dataclass(frozen=True, slots=True)
class SetUltracode:
    on: bool
    kind: Literal['ultracode'] = 'ultracode'


@dataclass(frozen=True, slots=True)
class SetModel:
    model: str
    effort: str                     # '' = the model has no effort setting
    kind: Literal['model'] = 'model'


Change: TypeAlias = SetUltracode | SetModel


# The answer of the controls route. HTTP 200, 409 and 503 in this order.
@dataclass(frozen=True, slots=True)
class Settled:
    receipt: str
    kind: Literal['settled'] = 'settled'


@dataclass(frozen=True, slots=True)
class Refused:                      # no key was pressed that changes the chat
    why: str
    kind: Literal['refused'] = 'refused'


@dataclass(frozen=True, slots=True)
class Unconfirmed:                  # keys were pressed; no receipt came
    why: str
    kind: Literal['unconfirmed'] = 'unconfirmed'


Outcome: TypeAlias = Settled | Refused | Unconfirmed


def refreshed(before: Fact[T], got: T | None, why: str, now: float) -> Fact[T]:
    """The only way a checked value changes. got None = the check failed because of `why`."""
    if got is not None:
        return Known(got, now)
    match before:
        case Known():
            return Known(before.value, before.at, why)
        case Unknown():
            return Unknown(why, before.since)
        case Unsupported():
            return before

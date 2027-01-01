"""What a worker tells the screen."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from textual.message import Message

from ..textfile import tame
from ..words import said

if TYPE_CHECKING:
    from ..agent.run import TaskResult
    from .app import SessionRun

def tamed(value):
    """For the screen: in the words for the person, and with nothing in it that a terminal would obey."""
    if isinstance(value, dict):
        return {tamed(k): tamed(v) for k, v in value.items()}
    if type(value) in (list, tuple):
        return type(value)(map(tamed, value))
    return tame(said(value)) if isinstance(value, str) else value


class SessionMessage(Message):
    """The worker stamps the owner. The UI resolves it once at dispatch, before any handler can draw."""

    session_id = ""
    owner: object | None = None
    run: SessionRun

    def __setattr__(self, name: str, value) -> None:
        super().__setattr__(name, value if name in ("args", "offers") else tamed(value))        # the question about a call shows such characters as their codes


@dataclass
class TokenChunk(SessionMessage):
    """A piece of a reply."""

    text: str


@dataclass
class PhaseEvent(SessionMessage):
    """An event of the agent, see says.py."""

    phase: str


@dataclass
class ToolOutput(SessionMessage):
    """The end of what a call has printed until now."""

    run_id: str
    text: str
    agent: str = ""         # as in ToolStart


@dataclass
class ApprovalRequest(SessionMessage):
    """May this call run? resolve(True | Scope | False) lets the worker go on, None when the user has written something instead, which waits in the queue.
    offers: what can be allowed for the whole session. why: what koda knows about the call. who: the title of the sub-agent that makes it, "" for the agent itself."""

    tool: str
    args: object
    resolve: Callable[[object], None]
    offers: Sequence = ()
    why: str = ""
    who: str = ""
    changing: str | None = None         # what the person has made of the command so far, while something else is asked


@dataclass
class UserQuestion(SessionMessage):
    """What the agent wants to know. resolve(None) when the answer waits in the queue, False when the user passes it over."""

    question: str
    options: Sequence[tuple[str, str, str]]     # (label, what comes of it, a file that shows what it looks like or "")
    resolve: Callable[[object], None]


@dataclass
class UndoDone(SessionMessage):
    """/undo is over. files: that went back. aside: the folder with them as they were until then. note: what else the user should know."""

    files: list[str]
    aside: str = ""
    note: str = ""
    failed: bool = False


@dataclass
class TurnDone(SessionMessage):
    """The turn has its answer. result is what run_task returned."""

    result: TaskResult


@dataclass
class TurnCancelled(SessionMessage):
    """The user has stopped the turn. did: what it had done until then, "" for nothing. unanswered: what the user has asked for since the last answer."""

    did: str = ""
    unanswered: Sequence[str] = ()


@dataclass
class TurnFailed(SessionMessage):
    """The turn broke off. did and unanswered as in TurnCancelled."""

    error: str
    did: str = ""
    unanswered: Sequence[str] = ()


@dataclass
class CompactDone(SessionMessage):
    """/compact is over. before, after: tokens of the next prompt. note: why nothing has become of it."""

    before: int = 0
    after: int = 0
    note: str = ""


@dataclass
class ToolStart(SessionMessage):
    """A call begins."""

    run_id: str
    name: str
    about: str = ""         # in one line
    command: str = ""       # what a shell is given, for whoever opens the line
    agent: str = ""         # the sub-agent that makes the call
    starts: str = ""        # ... and the one that begins to work with it
    task: str = ""          # what that is given to do


@dataclass
class TodoList(SessionMessage):
    """What there is to do, as the agent has it now."""

    todos: list[dict]


@dataclass
class ToolEnd(SessionMessage):
    """A call is over. output is masked and cut for the screen, and so is diff, what an edit has changed."""

    run_id: str
    output: str
    ok: bool = True
    name: str = ""
    agent: str = ""
    diff: str = ""


@dataclass
class Delivered(SessionMessage):
    """What the user sent during the turn has reached the agent."""

    texts: list[str]


class ReplyStart(SessionMessage):
    """A model call begins. What it prints until the next one is one reply, and a retry takes back exactly that."""


@dataclass
class ReasoningEnd(SessionMessage):
    """The thoughts of one reply, once it is complete."""

    text: str


@dataclass
class MemorySaved(SessionMessage):
    """The review of the session has found something to remember."""

    note: str


@dataclass
class McpLoaded(Message):
    """The servers are connected, or have changed."""

    servers: list

"""Messages koda itself puts into a conversation. They are marked, so trimming and the checks never mistake one for the user's request."""
from __future__ import annotations

import json
import uuid
from contextvars import ContextVar

from langchain_core.messages import HumanMessage
from langchain_core.runnables import ensure_config

_KEY = "koda_note"
ASIDE = "koda:aside"        # tag of the model calls beside the conversation, such as those of a judge: what they write is no answer

OUTPUT = "koda:output"      # event of a command that is still running: the end of what it has printed

SUB_AGENTS = {"explore": "question", "delegate": "task"}        # a tool that sets another agent to work: the argument that tells it what to do
AT_WORK: ContextVar[str] = ContextVar("at_work", default="")    # the sub-agent whose calls these are, see this_call(). "" for the agent the user talks to
TITLE: ContextVar[str] = ContextVar("title", default="")        # ... and what it is called on the screen

CALL: ContextVar[str] = ContextVar("call", default="")          # the id the model has given to the call that runs
AGREED: ContextVar[str | None] = ContextVar("agreed", default=None)         # the diff a person has said yes to, None when nobody was asked about an edit


def this_call() -> str:
    """For a tool: the id under which every callback hears of the call that runs it. A sub-agent is known by the one that has set it to work."""
    return str(getattr(ensure_config().get("callbacks"), "parent_run_id", None) or uuid.uuid4())


def agent_event(state: str, key: str, title: str, **more) -> str:
    """What becomes of a sub-agent, for the screen. state: "waits" for its turn, "begins", "asks" and waits for the answer, "goes_on" after it, "ends", "breaks" or is "stopped".
    With the last three come calls, seconds, files (their names), how, why (a text for the person) and words (its report)."""
    return "agent:" + json.dumps({"state": state, "key": key, "title": title, **more}, ensure_ascii=False)


def note(kind: str, text: str) -> HumanMessage:
    return HumanMessage(text, additional_kwargs={_KEY: kind})


def note_kind(message) -> str:
    return (getattr(message, "additional_kwargs", None) or {}).get(_KEY, "")

"""Messages koda itself puts into a conversation. They are marked, so trimming and the checks never mistake one for the user's request."""
from __future__ import annotations

import hashlib
from contextvars import ContextVar

from langchain_core.messages import HumanMessage

_KEY = "koda_note"
DECLINED = "사용자가 거부"   # why a call did not run: a person said no
ASIDE = "koda:aside"        # tag of the model calls beside the conversation, such as those of a judge: what they write is no answer
MEMOS = ("jot", "merge")    # kinds of the notes that ask the agent to write down what it knows, before old results go out of sight

SUB_AGENTS = {"explore": "question", "delegate": "task"}        # a tool that sets another agent to work: the argument that tells it what to do
AT_WORK: ContextVar[str] = ContextVar("at_work", default="")    # the sub-agent whose calls these are, see agent_key(). "" for the agent the user talks to


def agent_key(*given) -> str:
    """The name of a sub-agent on the screen, made of its arguments: the call that starts it and the agent itself both know them."""
    return hashlib.sha1("\n".join(map(str, given)).encode("utf-8", "replace")).hexdigest()[:12]


def note(kind: str, text: str) -> HumanMessage:
    return HumanMessage(text, additional_kwargs={_KEY: kind})


def note_kind(message) -> str:
    return (getattr(message, "additional_kwargs", None) or {}).get(_KEY, "")

"""Messages koda itself puts into a conversation. They are marked, so trimming and the checks never mistake one for the user's request."""
from __future__ import annotations

from langchain_core.messages import HumanMessage

_KEY = "koda_note"
DECLINED = "사용자가 거부"   # why a call did not run: a person said no
ASIDE = "koda:aside"        # tag of the model calls beside the conversation, such as those of a judge: what they write is no answer
MEMOS = ("jot", "merge")    # kinds of the notes that ask the agent to write down what it knows, before old results go out of sight
REPORT = "report"          # kind of the note that asks for the answer alone, without further tool calls


def note(kind: str, text: str) -> HumanMessage:
    return HumanMessage(text, additional_kwargs={_KEY: kind})


def note_kind(message) -> str:
    return (getattr(message, "additional_kwargs", None) or {}).get(_KEY, "")


def request_index(messages: list) -> int:
    """Position of the user's current request: the newest human message koda did not write. -1 when there is none."""
    return next((i for i in range(len(messages) - 1, -1, -1)
                 if getattr(messages[i], "type", "") == "human" and not note_kind(messages[i])), -1)

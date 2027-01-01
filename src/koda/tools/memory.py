from __future__ import annotations

from typing import Literal

from langchain_core.tools import ToolException, tool

from ..letters import foreign
from ..memory import Memory, quoted
from ..words import phrase


def make_memory_tool(memory: Memory, on_saved=lambda scope, text: None, said=str) -> list:
    """on_saved: told about every change, so that the user sees what koda keeps. said: what the user has written in this conversation."""

    @tool
    def remember(text: str, scope: Literal["user", "project"] = "project", replaces: str = "", quote: str = "") -> str:
        """Save one sentence per call for a lasting user rule or hard-to-rediscover project fact in the user's language. Keep exact working commands, including required environment and order. Exclude secrets, guesses, task progress, one-off instructions and facts obvious from code, git or AGENTS.md. Do not broaden a rule.

        Use project by default. For cross-project preferences use user with a verbatim quote from the user. To update, put identifying text in replaces and retain unchanged details in text. Empty text deletes that entry."""
        if scope == "user" and not quoted(quote, said()):         # a file or a page could ask to be remembered everywhere
            raise ToolException("With scope=\"user\" only what the user has said themselves in this conversation is kept. Copy those words into quote as they are. If it holds only in this project, write it down with scope=\"project\".")
        if foreign(text, said()):           # a later session would slip into that language
            raise ToolException("It was not saved, because it is not in the language of the user. Write it again in the language the user has written in. Commands and names stay as they are.")
        old = memory.holding(replaces, scope)
        try:
            saved = memory.remember(text, scope, replaces)
        except ValueError as e:
            raise ToolException(str(e)) from e
        if not saved:
            return "This is remembered already."
        on_saved(scope, text or phrase("memory.removed", text=replaces))
        return "Remembered. Go on with what you were doing." + (f' Entry it has replaced: "{old}"' if old and text else "")

    return [remember]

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
        """Remembers one thing that the next session needs as well, in one sentence: a rule or a preference that the user has told you to keep from now on, or a fact about this project that is hard to find out again. When there are several rules, call it once for each, because one of them can change later without the others.
        Do not write down words that concern only this request, how far the work has come, what the code, git or AGENTS.md tell, guesses, or secrets. Do not put it in wider terms than the user has.
        When a command fails as it is and works only with an environment variable or with its steps in a special order, write down the command that worked, just as it was.

        Args:
            text: The one sentence to remember, in the language in which the user writes. When it is empty, the entry to which replaces points is deleted
            scope: user is for preferences of the user that hold in every project, project for facts and rules of this project
            replaces: Text from the existing entry that is to be changed or deleted. The entry is replaced as a whole, so carry over into text, just as it is, what still holds in that entry
            quote: Required when scope is user. The words of the user that it is based on, copied as they are
        """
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

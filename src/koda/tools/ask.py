"""A question of the agent to the person in front of the screen, in the middle of its work. The answer is something the user says, so it enters the conversation as
their words, like whatever else they say while the agent works: a summary keeps those, and it would not keep the result of a tool."""
from __future__ import annotations

import asyncio

from langchain_core.tools import ToolException, tool
from pydantic import BaseModel, Field

from ..prompts import load_prompt, note_text
from ..screen.store import image_size
from ..threads import in_thread
from ..workspace import SandboxError, Workspace
from .vision import find_picture, no_picture

NAME = "ask_user"


class Option(BaseModel):
    label: str = Field(description="The name of the option, a few words in the language of the user's request")
    description: str = Field(default="", description="What happens when it is chosen, in one line and in the same language")
    picture: str = Field(default="", description="An image file to show when the user is to choose how something looks. Use one that render_page has made")


def reply(question: str, answer: str) -> str:
    """The words of the user when they answer. Together with the question, because they are read without it later: by whoever judges the work, in a summary, in
    the next session. "No" alone would be a no to the request."""
    return f"{question.strip()}\n→ {answer}"


def make_ask_tool(ask, ws: Workspace) -> list:
    """ask(question, [(label, description, file of a picture or "")]) waits for the person: False when they pass the question over, else their answer comes the way
    of all their words. ask.cancel() takes the question back. None: there is nobody to ask."""
    if ask is None:
        return []

    def found(path: str) -> str:
        try:
            picture = find_picture(ws, path) if path else None
        except (SandboxError, ValueError, OSError) as e:
            raise no_picture(ws, path, e) from e
        if picture and not image_size(picture):
            raise ToolException(note_text("no_image", path=path))
        return str(picture or "")

    @tool(description=load_prompt("tools/ask_user"))
    async def ask_user(question: str, options: list[Option]) -> str:
        shown = [(o.label, o.description, found(o.picture.strip())) for o in options if o.label.strip()]
        try:
            answered = await in_thread(ask, question, shown)
        except asyncio.CancelledError:
            ask.cancel()
            raise
        return note_text("passed_over" if answered is False else "answered")

    return [ask_user]

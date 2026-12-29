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
    label: str = Field(description="선택지의 이름, 몇 낱말")
    description: str = Field(default="", description="고르면 어떻게 되는지 한 줄로")
    picture: str = Field(default="", description="모양을 고르게 할 때 보여 줄 이미지 파일. render_page 가 만든 것을 쓴다")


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
        """
        Args:
            question: 무엇을 정해야 하는지 한두 문장으로
            options: 서로 다른 선택지 2~4개. 권하는 것을 맨 앞에 둔다
        """
        shown = [(o.label, o.description, found(o.picture.strip())) for o in options if o.label.strip()]
        try:
            answered = await in_thread(ask, question, shown)
        except asyncio.CancelledError:
            ask.cancel()
            raise
        return note_text("passed_over" if answered is False else "answered")

    return [ask_user]

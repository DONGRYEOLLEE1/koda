"""The list of what there is to do, which the user sees while the agent works through it. It is the agent's own word on what is left, so an answer that comes before its end can be told from one that is the end."""
from __future__ import annotations

from typing import Literal

from langchain_core.tools import tool
from pydantic import BaseModel, Field

NAME = "todo_write"


class Todo(BaseModel):
    content: str = Field(description="One thing to do, as a short phrase in the language of the user's request")
    status: Literal["pending", "in_progress", "completed"] = Field(description="pending: not yet, in_progress: being done now, completed: finished")


def in_words(todos: list[dict]) -> str:
    """2/5:the item that is worked on, for says.py"""
    now = next((t["content"] for t in todos if t["status"] == "in_progress"), "")
    return f"{sum(t['status'] == 'completed' for t in todos)}/{len(todos)}" + (f":{now}" if now else "")


def as_list(todos: list[dict]) -> str:
    return "\n".join(f"- [{'x' if t['status'] == 'completed' else ' '}] {t['content']}" for t in todos)


def last_list(entries) -> list[dict]:
    """The newest list in these entries of a conversation. One that was refused, for a slip in its JSON for example, leaves the one before in force."""
    taken = {e.data["call"] for e in entries if e.kind == "tool" and e.data["ok"]}
    for e in reversed(entries):
        for call in reversed(e.data["calls"] if e.kind == "ai" else []):
            if call["name"] == NAME and call["id"] in taken:
                try:
                    return [Todo.model_validate(t).model_dump() for t in call["args"].get("todos") or []]
                except (ValueError, AttributeError):
                    continue
    return []


def make_todo_tool(told):
    """told(list): puts it on the screen."""
    @tool
    def todo_write(todos: list[Todo]) -> str:
        """Shows a to-do list on the user's screen. Use it only for work that has several steps and so takes time, not for work that is done in two or three steps.
        Make the list when you begin, and each time you have finished an item, send the whole list again with the new status. Only the one item you are working on is in_progress.
        Do not call it on its own, call it in the same reply as the next tool call you are going to make. Set all items to completed before you write the last answer. Take out of the list what you have decided not to do, and give the reason in the answer.

        Args:
            todos: The whole list. It takes the place of the one before
        """
        items = [t.model_dump() for t in todos]
        told(items)
        return f"List updated: {in_words(items)}" if items else "List cleared."
    return [todo_write]

"""The list of what there is to do, which the user sees while the agent works through it. It is the agent's own word on what is left, so an answer that comes before its end can be told from one that is the end."""
from __future__ import annotations

from typing import Literal

from langchain_core.tools import tool
from pydantic import BaseModel, Field

from ..transcript import answered_calls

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
    accepted = [call["args"] for _, call, result in answered_calls(entries)
                if call["name"] == NAME and result.data.get("ok", True) and not result.data.get("fate")]
    for args in reversed(accepted):
        if isinstance(args, dict) and isinstance(todos := args.get("todos"), list):
            try:
                return [Todo.model_validate(t).model_dump() for t in todos]
            except ValueError:
                continue
    return []


def make_todo_tool(told):
    """told(list): puts it on the screen."""
    @tool
    def todo_write(todos: list[Todo]) -> str:
        """Show a list only for lengthy work beyond three steps. Send the whole list alongside the next tool call at start and after each completed step. Mark one item in_progress. Finish all before answering, removing dropped steps and explaining why."""
        items = [t.model_dump() for t in todos]
        told(items)
        return f"List updated: {in_words(items)}" if items else "List cleared."
    return [todo_write]

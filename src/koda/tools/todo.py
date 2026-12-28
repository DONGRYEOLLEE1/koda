"""The list of what there is to do, which the user sees while the agent works through it. It is the agent's own word on what is left, so an answer that comes before its end can be told from one that is the end."""
from __future__ import annotations

from typing import Literal

from langchain_core.tools import tool
from pydantic import BaseModel, Field

NAME = "todo_write"


class Todo(BaseModel):
    content: str = Field(description="할 일 하나를 짧은 구절로")
    status: Literal["pending", "in_progress", "completed"] = Field(description="pending 아직, in_progress 지금 하는 중, completed 끝남")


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
        """할 일 목록을 사용자의 화면에 보인다. 단계가 여럿이라 시간이 걸리는 일에만 쓰고, 두세 단계로 끝나는 일에는 쓰지 않는다.
        시작할 때 목록을 만들고, 한 항목을 끝낼 때마다 전체 목록을 다시 보내 상태를 고친다. 지금 하는 것 하나만 in_progress 로 둔다.
        이것만 따로 호출하지 말고 다음에 할 도구 호출과 한 응답에서 함께 호출한다. 마지막 답을 쓰기 전에 모두 completed 로 바꾼다. 하지 않기로 한 것은 목록에서 빼고 답에 이유를 적는다.

        Args:
            todos: 전체 목록. 앞의 목록을 대신한다
        """
        items = [t.model_dump() for t in todos]
        told(items)
        return f"목록을 고쳤다: {in_words(items)}" if items else "목록을 비웠다."
    return [todo_write]

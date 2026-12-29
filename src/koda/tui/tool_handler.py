from __future__ import annotations

import asyncio

from langchain_core.callbacks import BaseCallbackHandler

from ..artifacts import redact
from ..notes import ASIDE, AT_WORK, SUB_AGENTS, agent_key
from ..tools import ask, todo
from ..transcript import text_of
from .model import ReasoningEnd, ReplyStart, TodoList, ToolEnd, ToolStart

_SHOWN = 20_000     # characters of a text that the screen keeps. Whoever has allowed edits for the session sees a change here only

# What a tool is called on the screen, and the arguments that say what a call is about: the first one that is given.
_TOOLS = {
    "read_file": ("읽기", "path"),
    "list_files": ("목록", "path"),
    "search_text": ("검색", "query"),
    "run_readonly_command": ("조사", "description", "command"),
    "run_command": ("명령", "description", "command"),
    "job": ("뒤에서 도는 명령 확인",),
    "write_file": ("쓰기", "path"),
    "edit_file": ("수정", "path"),
    "multi_edit": ("다중수정", "path"),
    "patch_file": ("패치", "path"),
    "delete_path": ("삭제", "path"),
    "undo": ("앞 요청 되돌리기",),
    "explore": ("탐색 위임", "question"),
    "delegate": ("일 맡기기", "title"),
    "parse_screen": ("화면 분석", "path"),
    "render_page": ("렌더", "target"),
    "screen_diff": ("화면 비교", "after"),
    "analyze_image": ("이미지 보기", "path"),
    "read_artifact": ("긴 출력 다시 읽기",),
    "recall": ("앞 대화 찾아보기", "query"),
    "remember": ("기억해 두기", "text"),
    "skill": ("스킬 읽기", "name"),
    todo.NAME: ("할 일 목록",),
    ask.NAME: ("질문", "question"),
}
LOOKS = frozenset({"read_file", "list_files", "search_text", "run_readonly_command"})       # one after the other they share a line


def label_of(tool: str) -> str:
    return _TOOLS[tool][0] if tool in _TOOLS else tool


def about(tool: str, args: dict) -> str:
    """What a call is about, in one line. A tool koda does not know, such as one of an MCP server, is told by its first text."""
    keys = _TOOLS[tool][1:] if tool in _TOOLS else args
    text = next((v for k in keys if isinstance(v := args.get(k), str) and v.strip()), "")
    return shown(" ".join(text.split()))


def title_of(tool: str, what: str = "") -> str:
    return f"{label_of(tool)} · {what}" if what else label_of(tool)


def shown(text: str) -> str:
    """What the screen gets of a text. Cut before it is masked: an output can be megabytes long, and koda stands still while a pattern runs over it."""
    return redact(text[:_SHOWN])[0] + (" …(생략)" if len(text) > _SHOWN else "")


class ToolActivityHandler(BaseCallbackHandler):
    """Tells the screen what the agent and its sub-agents do."""

    def __init__(self, post) -> None:
        self._post = post
        self._names: dict[str, str] = {}        # of the tools that run, by the id of the call

    def on_tool_start(self, serialized, input_str, *, run_id=None, inputs=None, **kwargs) -> None:
        name = (serialized or {}).get("name") or "tool"
        self._names[str(run_id)] = name
        args = inputs if isinstance(inputs, dict) else {}
        if name == todo.NAME:           # the list itself stands on the screen, so there is no step to show
            self._post(TodoList([t if isinstance(t, dict) else t.model_dump() for t in args.get("todos") or []]))
            return
        if name == ask.NAME:            # nor for a question, which stands there itself
            return
        starts = agent_key(args.get("title", ""), args.get(SUB_AGENTS[name])) if name in SUB_AGENTS else ""
        self._post(ToolStart(str(run_id), name, about(name, args), shown(str(args.get("command") or "")), AT_WORK.get(), starts))

    def on_tool_end(self, output, *, run_id=None, **kwargs) -> None:
        self._ended(str(run_id), _to_text(output), getattr(output, "status", "") != "error")

    def on_tool_error(self, error, *, run_id=None, **kwargs) -> None:
        if not isinstance(error, asyncio.CancelledError):       # the user stopped the turn, and the screen says so itself
            self._ended(str(run_id), f"{type(error).__name__}: {error}", False)

    def _ended(self, run_id: str, text: str, ok: bool) -> None:
        name = self._names.pop(run_id, "")
        if name in (todo.NAME, ask.NAME):
            return
        self._post(ToolEnd(run_id, shown(text if ok else f"오류: {text}"), ok=ok, name=name, agent=AT_WORK.get()))

    @staticmethod
    def _of_the_agent(tags) -> bool:
        """Not a call beside the conversation, such as a judge's, and not one of a sub-agent, which has a conversation of its own."""
        return ASIDE not in (tags or ()) and not AT_WORK.get()

    def on_chat_model_start(self, serialized, messages, *, tags=None, **kwargs) -> None:
        if self._of_the_agent(tags):
            self._post(ReplyStart())

    def on_llm_end(self, response, *, tags=None, **kwargs) -> None:
        if not self._of_the_agent(tags):
            return
        for generations in response.generations:
            for g in generations:
                if thought := (g.message.additional_kwargs.get("reasoning_content") or "").strip():
                    self._post(ReasoningEnd(shown(thought)))


def _to_text(output) -> str:
    """What the screen shows of a result: its text, and the diff an edit hands over beside it."""
    content, beside = getattr(output, "content", output), getattr(output, "artifact", None)
    text = content if isinstance(content, str) else text_of(content) or str(content)       # tools of servers give a list of blocks
    return f"{text}\n{beside}" if beside and isinstance(beside, str) else text

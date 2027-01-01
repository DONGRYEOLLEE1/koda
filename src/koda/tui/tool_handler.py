from __future__ import annotations

import asyncio
import os

from langchain_core.callbacks import BaseCallbackHandler
from rich.cells import cell_len

from ..credentials import redact
from ..diffs import counts, shortened
from ..notes import ASIDE, AT_WORK, OUTPUT, SUB_AGENTS
from ..toolnames import EDIT_TOOLS
from ..tools import ask, todo
from ..tools.edit import Written
from ..transcript import text_of
from ..words import phrase
from .model import ReasoningEnd, ReplyStart, TodoList, ToolEnd, ToolOutput, ToolStart

_SHOWN = 20_000     # characters of a text that the screen keeps. Whoever has allowed edits for the session sees a change here only

# The tools with a name of their own on the screen, and the arguments that say what a call is about: the first one that is given.
_TOOLS = {
    "read_file": ("path",),
    "list_files": ("path",),
    "search_text": ("query",),
    "run_readonly_command": ("description", "command"),
    "run_command": ("description", "command"),
    "job": (),
    "write_file": ("path",),
    "edit_file": ("path",),
    "multi_edit": ("path",),
    "patch_file": ("path",),
    "delete_path": ("path",),
    "undo": (),
    "explore": ("question",),
    "delegate": ("title",),
    "parse_screen": ("path",),
    "render_page": ("target",),
    "screen_diff": ("after",),
    "analyze_image": ("path",),
    "read_artifact": (),
    "recall": ("query",),
    "remember": ("text",),
    "skill": ("name",),
    todo.NAME: (),
    ask.NAME: ("question",),
}
LOOKS = frozenset({"read_file", "list_files", "search_text", "run_readonly_command"})       # one after the other they share a line


def label_of(tool: str) -> str:
    return phrase(f"tool.{tool}") if tool in _TOOLS else tool


def about(tool: str, args: dict) -> str:
    """What a call is about, in one line. A tool koda does not know, such as one of an MCP server, is told by its first text."""
    keys = _TOOLS.get(tool, args)
    text = next((v for k in keys if isinstance(v := args.get(k), str) and v.strip()), "")
    return shown(" ".join(text.split()))


def edit_label(tool: str, diff: str) -> str:
    """Of an edit that is known. A diff from nothing makes a file, or fills one that was empty."""
    return phrase("tool.new_file") if tool == "write_file" and diff.startswith("@@ -0,0 ") else label_of(tool)


def title_of(tool: str, what: str = "") -> str:
    return f"{label_of(tool)} · {what}" if what else label_of(tool)


def from_home(path: str) -> str:
    """As a shell writes it."""
    home = os.path.expanduser("~")
    return f"~{path[len(home):]}" if home != "~" and (path == home or path.startswith(home + os.sep)) else path


def end_of(line: str, width: int) -> str:
    """As much of the end of a line as there are cells for it. width: 0 and less where nobody knows it yet."""
    if width < 2 or cell_len(line) <= width:
        return line
    start, room = len(line), width - 1
    while start and room >= (cells := cell_len(line[start - 1])):
        start, room = start - 1, room - cells
    return f"…{line[start:]}"


def changed(diff: str) -> str:
    """`+3 -1`, "" when no line is another one."""
    return " ".join(f"{sign}{n}" for sign, n in zip("+-", counts(diff)) if n)


def shown(text: str) -> str:
    """What the screen gets of a text: of a long one both ends, because a program says at its end how it went. Cut before it is masked: an output can be megabytes long,
    and koda stands still while a pattern runs over it. And between lines, or half a key would be left that no pattern knows."""
    if len(text) > _SHOWN:
        head, tail = text[:_SHOWN // 2], text[-_SHOWN // 2:]
        text = f"{head[:head.rfind('\n')] if '\n' in head else head}\n{phrase('tool.cut')}\n{tail[tail.find('\n') + 1:]}"
    return redact(text)[0]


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
        begins = (str(run_id), shown(str(args.get(SUB_AGENTS[name]) or ""))) if name in SUB_AGENTS else ()
        self._post(ToolStart(str(run_id), name, about(name, args), shown(str(args.get("command") or "")), AT_WORK.get(), *begins))

    def on_custom_event(self, name, data, *, run_id=None, **kwargs) -> None:
        if name == OUTPUT:
            self._post(ToolOutput(str(run_id), shown(data), AT_WORK.get()))

    def on_tool_end(self, output, *, run_id=None, **kwargs) -> None:
        self._ended(str(run_id), _to_text(output), getattr(output, "status", "") != "error", getattr(output, "artifact", None))

    def on_tool_error(self, error, *, run_id=None, **kwargs) -> None:
        if not isinstance(error, asyncio.CancelledError):       # the user stopped the turn, and the screen says so itself
            self._ended(str(run_id), f"{type(error).__name__}: {error}", False)

    def _ended(self, run_id: str, text: str, ok: bool, beside=None) -> None:
        name = self._names.pop(run_id, "")
        if name in (todo.NAME, ask.NAME):
            return
        diff = beside.diff if isinstance(beside, Written) else beside
        self._post(ToolEnd(run_id, shown(text if ok else phrase("tool.error", text=text)), ok=ok, name=name, agent=AT_WORK.get(),
                           diff=shortened(redact(diff)[0], _SHOWN) if name in EDIT_TOOLS and diff else ""))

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
    content = getattr(output, "content", output)
    return content if isinstance(content, str) else text_of(content) or str(content)       # tools of servers give a list of blocks

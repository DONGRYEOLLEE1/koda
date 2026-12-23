from __future__ import annotations

import asyncio
import json
import shlex

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.errors import GraphBubbleUp

from ..tools import SAFE_TOOLS

# Argument names other harnesses use and models have been trained on.
_ALIASES = {
    "old_text": "old", "old_string": "old", "oldText": "old", "oldString": "old",
    "new_text": "new", "new_string": "new", "newText": "new", "newString": "new",
    "file_path": "path", "filePath": "path", "filepath": "path", "filename": "path",
    "pattern": "query", "cmd": "command",
}
_OWN_TOOLS = SAFE_TOOLS | {"run_command", "write_file", "edit_file", "multi_edit", "patch_file", "create_dir", "delete_path"}


def tool_error(call: dict, text: str) -> ToolMessage:
    return ToolMessage(content=text, tool_call_id=call.get("id") or "", name=call.get("name"), status="error")


def own_content(message: AIMessage):
    """The content without its copies of the tool calls. The Responses API keeps them there too, and LangChain writes them again from tool_calls, so a call that is changed must not survive in the content."""
    content = message.content
    return [b for b in content if not (isinstance(b, dict) and b.get("type") == "function_call")] if isinstance(content, list) else content


def last_ai(messages) -> AIMessage | None:
    return next((m for m in reversed(messages or []) if isinstance(m, AIMessage)), None)


def _rename(item: dict) -> dict:
    out = dict(item)
    for alias, name in _ALIASES.items():
        if alias in out and name not in out:
            out[name] = out.pop(alias)
    return out


def normalize_args(call: dict) -> dict:
    """The same call with koda's argument names, and a multi_edit list that arrived as a JSON string unpacked."""
    args = call.get("args")
    if call.get("name") not in _OWN_TOOLS or not isinstance(args, dict):
        return call
    args = _rename(args)
    if call["name"] in ("run_command", "run_readonly_command") and "argv" in args:      # one command only, so that what the gates read is what runs
        argv = args.pop("argv")
        args.setdefault("command", shlex.join(map(str, argv)) if isinstance(argv, list) else str(argv))
    edits = args.get("edits")
    if isinstance(edits, str):
        try:
            edits = json.loads(edits)
        except ValueError:
            pass
    if isinstance(edits, list):
        args["edits"] = [_rename(e) if isinstance(e, dict) else e for e in edits]
    return {**call, "args": args}


class NormalizeArgsMiddleware(AgentMiddleware):
    """Outermost, so that every later check, the deny gate above all, reads the arguments the tool will really get."""

    @staticmethod
    def _fixed(request):
        call = normalize_args(request.tool_call)
        return request if call is request.tool_call else request.override(tool_call=call)

    def wrap_tool_call(self, request, handler):
        return handler(self._fixed(request))

    async def awrap_tool_call(self, request, handler):
        return await handler(self._fixed(request))


def _in_order(name: str) -> bool:
    """Whether later calls can depend on this one. A render only writes under .koda, but the comparison after it reads what it wrote."""
    return name not in SAFE_TOOLS or name == "render_page"


class ToolOrderMiddleware(AgentMiddleware):
    """Runs the calls of one reply in the order the model wrote them whenever order can matter.

    LangGraph starts every call of a reply at once. Two edits of one file then overwrite each other, and a test can run before the edit it is meant to check. Read-only calls still run side by side; any other call waits for all earlier ones, and later calls wait for it.
    """

    def __init__(self):
        super().__init__()
        self._done: dict[tuple, asyncio.Event] = {}      # some servers number the calls of every reply from zero again

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        messages = (request.state or {}).get("messages") or []
        reply = last_ai(messages)
        calls = reply.tool_calls if reply else []
        same_id = [i for i, c in enumerate(calls) if c["id"] == call["id"]]
        if len(calls) < 2 or not same_id:
            return await handler(request)
        at = next((i for i in same_id if normalize_args(calls[i])["args"] == call["args"]), same_id[0])      # some servers repeat an id within one reply
        alone = _in_order(call["name"])
        # A call that was refused before it could start already has its answer and will never report that it finished. Only answers to this reply count: ids can start from zero again in every reply.
        since = next(i for i in range(len(messages) - 1, -1, -1) if messages[i] is reply)
        answered = {m.tool_call_id for m in messages[since + 1:] if isinstance(m, ToolMessage)}
        waits_for = [(reply.id, i) for i, c in enumerate(calls[:at]) if (alone or _in_order(c["name"])) and c["id"] not in answered]
        try:
            for key in waits_for:
                await self._event(key).wait()
            return await handler(request)
        finally:
            self._event((reply.id, at)).set()

    def _event(self, key: tuple) -> asyncio.Event:
        return self._done.setdefault(key, asyncio.Event())


class ToolErrorMiddleware(AgentMiddleware):
    """A tool that raises answers with the error, so the model can react. Without this one missing permission ends the whole turn."""

    def wrap_tool_call(self, request, handler):
        try:
            return handler(request)
        except GraphBubbleUp:
            raise
        except Exception as e:
            return tool_error(request.tool_call, f"오류: {type(e).__name__}: {e}")

    async def awrap_tool_call(self, request, handler):
        try:
            return await handler(request)
        except GraphBubbleUp:
            raise
        except Exception as e:
            return tool_error(request.tool_call, f"오류: {type(e).__name__}: {e}")

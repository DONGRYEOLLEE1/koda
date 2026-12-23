from __future__ import annotations

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage, RemoveMessage

from ..notes import note, note_kind
from .tool_calls import own_content, tool_error

_CUT_CALL = ("오류: 응답이 출력 한도에서 잘려 이 도구 호출은 실행하지 않았다. 파일은 바뀌지 않았다. "
             "내용을 나눠라: write_file 로 앞부분을 먼저 만들고, 나머지는 patch_file 의 파일 끝 삽입이나 edit_file 로 이어 붙여라.")
_BAD_JSON = "오류: 도구 인자가 올바른 JSON 이 아니라 실행하지 않았다({error}). 따옴표와 역슬래시를 이스케이프해 같은 호출을 다시 하라."
_GO_ON = "(koda: 답이 출력 한도에서 잘렸다. 같은 내용을 되풀이하지 말고 끊긴 자리부터 이어서 써라.)"
_THOUGHT_TOO_LONG = "(koda: 생각이 출력 한도를 다 써서 답도 도구 호출도 나오지 않았다. 다음 한 단계만 짧게 정하고 바로 도구를 호출하거나 답하라.)"
_KEPT_ARG_CHARS = 400


def was_cut(message) -> bool:
    meta = getattr(message, "response_metadata", None) or {}
    return meta.get("finish_reason") == "length" or meta.get("status") == "incomplete"


def _shorten(args):
    """The model only needs to recognise its own cut call; the full text would fill the context for nothing."""
    if not isinstance(args, dict):
        return {}
    return {k: v[:_KEPT_ARG_CHARS] + "…(잘림)" if isinstance(v, str) and len(v) > _KEPT_ARG_CHARS else v for k, v in args.items()}


class ReplyGuardMiddleware(AgentMiddleware):
    """Replies that cannot be used as they are go back to the model. Left alone, half a file is written as if it were whole, and a reply whose only tool call is broken JSON ends the turn as if the work were done."""

    def __init__(self, limit: int = 3):
        super().__init__()
        self._limit = limit
        self._in_a_row = 0

    def before_agent(self, state, runtime):
        messages = (state or {}).get("messages") or []
        if not (messages and note_kind(messages[-1])):      # sent back into the same conversation: the count goes on
            self._in_a_row = 0

    async def abefore_agent(self, state, runtime):
        self.before_agent(state, runtime)

    def _check(self, state) -> dict | None:
        reply = state["messages"][-1]
        if not isinstance(reply, AIMessage):
            return None
        cut, broken = was_cut(reply), list(reply.invalid_tool_calls or [])
        cut_ids = set(reply.additional_kwargs.get("cut_calls") or [])       # not every server says that it cut a reply
        refused = [c for c in reply.tool_calls if cut or c["id"] in cut_ids]
        if not (cut or refused or broken):
            self._in_a_row = 0
            return None
        self._in_a_row += 1
        go = "model" if self._in_a_row <= self._limit else "end"
        if not reply.tool_calls and not broken:
            if reply.text.strip():
                return {"messages": [note("cut", _GO_ON)], "jump_to": go} if go == "model" else None
            return {"messages": [RemoveMessage(id=reply.id), note("cut", _THOUGHT_TOO_LONG)], "jump_to": go}
        # Servers parse the arguments of earlier calls again, so broken ones are stored as an empty call with its error.
        emptied = [{"name": c.get("name") or "unknown", "args": {}, "id": c.get("id"), "type": "tool_call"} for c in broken]
        kept = [{**c, "args": _shorten(c["args"])} if c in refused else c for c in reply.tool_calls]
        answers = [tool_error(c, _CUT_CALL) for c in refused]
        answers += [tool_error(c, _CUT_CALL if cut else _BAD_JSON.format(error=str(c.get("error") or "파싱 실패")[:160])) for c in broken]
        extra = {k: v for k, v in reply.additional_kwargs.items() if k != "cut_calls"}
        # Without its usage: what the server counted was the whole reply, not what is kept of it.
        stored = reply.model_copy(update={"tool_calls": [*kept, *emptied], "invalid_tool_calls": [], "additional_kwargs": extra, "content": own_content(reply), "usage_metadata": None})
        update = {"messages": [stored, *answers]}
        if len(refused) == len(reply.tool_calls):       # otherwise the intact calls of the same reply still run
            update["jump_to"] = go
        return update

    @hook_config(can_jump_to=["model", "end"])
    def after_model(self, state, runtime):
        return self._check(state)

    @hook_config(can_jump_to=["model", "end"])
    async def aafter_model(self, state, runtime):
        return self._check(state)

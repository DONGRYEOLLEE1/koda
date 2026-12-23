from __future__ import annotations

import json

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import ToolMessage

from ..notes import REPORT, note, note_kind

_WARN_AT = 0.8
_SAME_NOTE, _SAME_STOP = 3, 5      # identical calls in a row with an identical result: say so, then stop running them
_SAME_END = 3                      # refusals of that same call before the run is wound up: the model is stuck
_IGNORED_ROUNDS = 2                # model rounds that still call tools after the limit before the run is ended


class StepBudgetMiddleware(AgentMiddleware):
    """max_steps: tool calls allowed for one request. The count goes on when koda sends the agent back into the same conversation.

    A limit has to end the run. Refusing calls alone is a request the model can ignore: it kept calling for hundreds of rounds in tests.
    """

    def __init__(self, max_steps: int):
        super().__init__()
        self._max = max_steps
        self._reset()

    def _reset(self) -> None:
        self._n = self._ignored = 0
        self._last: tuple | None = None
        self._same = self._insisted = 0
        self._warned = False

    @property
    def _over(self) -> str:
        """Why no more tools run, or "" while they may."""
        if self._insisted >= _SAME_END:
            return f"같은 호출을 {self._same + self._insisted}번 되풀이해 여기서 멈춘다"
        return f"이 요청에 쓸 수 있는 도구 호출 {self._max}회를 모두 썼다" if self._n >= self._max else ""

    def before_agent(self, state, runtime):
        messages = (state or {}).get("messages") or []
        if not (messages and note_kind(messages[-1])):
            self._reset()
        self._ignored = 0

    async def abefore_agent(self, state, runtime):
        self.before_agent(state, runtime)

    # --- tool calls ---

    @staticmethod
    def _error(call: dict, text: str) -> ToolMessage:
        return ToolMessage(content=text, tool_call_id=call.get("id") or "", name=call.get("name"), status="error")

    @staticmethod
    def _key(call: dict) -> tuple:
        return call.get("name"), json.dumps(call.get("args"), sort_keys=True, ensure_ascii=False, default=str)

    def _refusal(self, request) -> ToolMessage | None:
        """초과·반복 호출이면 error ToolMessage, 아니면 None. 호출 시도마다 카운트를 올린다."""
        call = getattr(request, "tool_call", {}) or {}
        if over := self._over:
            return self._error(call, f"실행하지 않음(도구 스텝 상한): {over}. 더는 도구를 호출하지 말고, 지금까지 수집한 정보만으로 최종 답을 작성하라.")
        self._n += 1
        if self._last and self._last[0] == self._key(call) and self._same >= _SAME_STOP:
            self._insisted += 1
            return self._error(call, f"실행하지 않음: 같은 호출을 {self._same}번 연속했고 결과가 매번 같았다. 다른 방법을 쓰거나, 확인이 끝났으면 다음 단계로 넘어가라.")
        return None

    def _noted(self, request, result):
        """Adds what the model should know about its own calls: a repeated identical result, or a budget running out."""
        content = getattr(result, "content", None)
        key = self._key(getattr(request, "tool_call", {}) or {}), str(content)
        self._same = self._same + 1 if key == self._last else 1
        self._insisted = 0
        self._last = key
        if isinstance(content, str):
            if self._same >= _SAME_NOTE:
                content += f"\n(koda: 같은 호출을 {self._same}번 연속했고 결과가 같다. 새로 알 수 있는 것이 없다.)"
            if self._n >= max(1, int(self._max * _WARN_AT)) and not self._warned:
                self._warned = True
                content += f"\n(koda: 도구 호출 {self._n}/{self._max}회. 남은 호출 안에서 수정과 확인을 마무리하라.)"
            result.content = content
        return result

    def wrap_tool_call(self, request, handler):
        return self._refusal(request) or self._noted(request, handler(request))

    async def awrap_tool_call(self, request, handler):
        return self._refusal(request) or self._noted(request, await handler(request))

    # --- the end of the budget ---

    @hook_config(can_jump_to=["end"])
    def before_model(self, state, runtime):
        if not self._over:
            return None
        self._ignored += 1
        return {"jump_to": "end"} if self._ignored > _IGNORED_ROUNDS else None

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state, runtime):
        return self.before_model(state, runtime)

    def _closing(self, request):
        """The last model call: same prompt and tools, so the server's prefix cache holds, but no further calls."""
        if not getattr(request, "tools", None):
            return request
        if not self._over:
            return request.override(tool_choice="none") if note_kind(request.messages[-1]) == REPORT else request
        text = f"(koda: {self._over}. 도구를 호출하지 말고 지금까지의 결과로 답하라. 끝낸 것과 끝내지 못한 것을 구분해 적어라.)"
        return request.override(tool_choice="none", messages=[*request.messages, note("limit", text)])

    def wrap_model_call(self, request, handler):
        return handler(self._closing(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._closing(request))

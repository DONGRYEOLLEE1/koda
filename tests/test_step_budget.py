from __future__ import annotations

import asyncio
from types import SimpleNamespace

from langchain.agents import create_agent
from langchain.tools import tool
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr

from koda.middleware.step_budget import StepBudgetMiddleware
from koda.notes import note


def _req(n=0, name="read_file"):
    return SimpleNamespace(tool_call={"name": name, "args": {"offset": n}, "id": f"t{n}"})


def _counting_handler(ran: list, text="ok"):
    def handler(request):
        ran.append(request.tool_call["args"]["offset"])
        return ToolMessage(content=text, tool_call_id=request.tool_call["id"])

    return handler


def test_allows_up_to_the_limit_then_refuses():
    ran: list = []
    mw = StepBudgetMiddleware(max_steps=5)
    results = [mw.wrap_tool_call(_req(i), _counting_handler(ran)) for i in range(6)]
    assert ran == [0, 1, 2, 3, 4]
    assert [r.content for r in results[:3]] == ["ok"] * 3
    assert "4/5회" in results[3].content                        # told once, while there is still room to finish
    assert results[4].content == "ok"
    assert results[5].status == "error" and "상한" in results[5].content and results[5].tool_call_id == "t5"


def test_count_starts_again_with_a_request_and_goes_on_after_a_koda_note():
    ran: list = []
    mw = StepBudgetMiddleware(max_steps=1)
    mw.wrap_tool_call(_req(0), _counting_handler(ran))
    mw.before_agent({"messages": [HumanMessage("요청"), note("verify", "이어서 해라")]}, None)
    assert mw.wrap_tool_call(_req(1), _counting_handler(ran)).status == "error"
    mw.before_agent({"messages": [HumanMessage("다음 요청")]}, None)
    assert mw.wrap_tool_call(_req(2), _counting_handler(ran)).status != "error"
    assert ran == [0, 2]


def test_same_call_with_the_same_result_is_noted_then_stopped():
    ran: list = []
    mw = StepBudgetMiddleware(max_steps=50)
    results = [mw.wrap_tool_call(_req(0), _counting_handler(ran)) for _ in range(6)]
    assert [("연속" in r.content) for r in results] == [False, False, True, True, True, True]
    assert len(ran) == 5 and results[5].status == "error"
    assert mw.wrap_tool_call(_req(1), _counting_handler(ran)).content == "ok"       # another call is free again


def test_async_path_gates():
    ran: list = []
    mw = StepBudgetMiddleware(max_steps=2)

    async def ahandler(request):
        return _counting_handler(ran)(request)

    async def run():
        await mw.abefore_agent(state={}, runtime=None)
        return [await mw.awrap_tool_call(_req(i), ahandler) for i in range(3)]

    results = asyncio.run(run())
    assert ran == [0, 1] and [r.status for r in results] == ["success", "success", "error"]


# --- 실제 create_agent 루프에서 캡·리셋이 동작하는지 (before_agent 훅이 프레임워크에서 발화) ---


class _Scripted(BaseChatModel):
    responses: list
    _i: int = PrivateAttr(default=0)

    def bind_tools(self, tools, **kw):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        msg = self.responses[self._i]
        self._i += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])

    @property
    def _llm_type(self) -> str:
        return "scripted"


def test_e2e_caps_real_loop_and_resets_per_invocation():
    counter = {"n": 0}

    @tool
    def ping() -> str:
        """카운터를 올린다."""
        counter["n"] += 1
        return "pong"

    def call():
        return AIMessage(content="", tool_calls=[{"name": "ping", "args": {}, "id": "x"}])

    # 실행 2회분: 각 [tool, tool, (상한 초과로 차단될)tool, 최종답].
    model = _Scripted(responses=[
        call(), call(), call(), AIMessage(content="끝1"),
        call(), call(), call(), AIMessage(content="끝2"),
    ])
    agent = create_agent(model, [ping], middleware=[StepBudgetMiddleware(max_steps=2)])

    r1 = agent.invoke({"messages": [{"role": "user", "content": "go"}]})
    assert counter["n"] == 2                     # 상한 2 → 도구 2회만 실행, 3번째는 error 반환
    assert r1["messages"][-1].content == "끝1"

    r2 = agent.invoke({"messages": [{"role": "user", "content": "again"}]})
    # before_agent 가 실제로 호출돼 예산이 리셋되면 다시 2회 허용(총 4). 리셋 안 되면 2 유지.
    assert counter["n"] == 4
    assert r2["messages"][-1].content == "끝2"

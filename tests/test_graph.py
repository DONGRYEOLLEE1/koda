from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from harness import Run, calls, says

import koda.agents.graph as G
from koda.agents.graph import _build_graph, _vision_methods, conversation
from koda.llm import STRUCTURED_METHODS, set_structured_method
from koda.workspace import Workspace


@pytest.fixture(autouse=True)
def _reset_structured_method():
    # run_task pins the structured-output method process-wide; later test files must not inherit it.
    yield
    set_structured_method("")


class _FakeTool:
    def __init__(self, name):
        self.name = name


def test_vision_methods_follow_vision_structured_method():
    assert _vision_methods(SimpleNamespace(vision_structured_method="")) is None
    assert _vision_methods(SimpleNamespace(vision_structured_method="json_schema")) == ("json_schema",)
    assert _vision_methods(SimpleNamespace(vision_structured_method="auto")) == STRUCTURED_METHODS


# --- wiring ---

def test_every_route_leads_to_one_agent_and_ends(tmp_path):
    g = _build_graph(None, None, Workspace(tmp_path), lambda n, a: True, lambda t: None, lambda p: None, []).get_graph()
    agents = {"answer", "reader", "investigator", "coder"}
    assert {(e.source, e.target) for e in g.edges} == {("__start__", "route")} | {("route", a) for a in agents} | {(a, "__end__") for a in agents}


@pytest.mark.parametrize("route, agent", [("answer", "answer"), ("read", "reader"), ("inspect", "investigator"), ("edit", "coder")])
def test_route_picks_the_agent(tmp_path, monkeypatch, route, agent):
    built = []
    for name, spec in G.AGENTS.items():
        monkeypatch.setitem(G.AGENTS, name, SimpleNamespace(build=lambda *a, _n=name, _s=spec, **k: built.append(_n) or _s.build(*a, **k)))
    run = Run(tmp_path, [calls(("list_files", {"path": "."})) if route != "answer" else says("답"), says("답")], route=route)
    assert run()["answer"] == "답"
    assert built == [agent]


class _CaptureSpec:
    """Stands in for an AGENTS entry and keeps what it was built with."""

    def __init__(self, spec):
        self.spec, self.models, self.tools, self.kw = spec, [], [], {}

    def build(self, model, ws, approver, extra_tools=(), **kw):
        self.models.append(model)
        self.tools, self.kw = list(extra_tools), kw
        return self.spec.build(model, ws, approver, extra_tools=[t for t in extra_tools if hasattr(t, "args_schema")], **kw)


def test_answer_gets_mcp_only_and_no_project_rules(monkeypatch, tmp_path):
    # With file tools or explore in hand the model searches before it answers what it already knows.
    spy = _CaptureSpec(G.AGENTS["answer"])
    monkeypatch.setitem(G.AGENTS, "answer", spy)
    run = Run(tmp_path, [says("배스천은 폐쇄망의 유일한 출입구 서버다.")], route="answer")
    run.graph = _build_graph(run.model, run.model, Workspace(tmp_path), lambda n, a: True, lambda t: None, lambda p: None, [_FakeTool("web_search_exa")],
                             project=SimpleNamespace(prompt=lambda: "규칙", rules="규칙"))
    final = run()
    assert final["route"] == "answer" and final.get("verdict") is None
    assert [t.name for t in spy.tools] == ["web_search_exa"] and spy.kw["project"] is None


def test_reader_and_explore_use_their_own_thinking_budget(monkeypatch, tmp_path):
    reader, explore = _CaptureSpec(G.AGENTS["reader"]), _CaptureSpec(G.AGENTS["explore"])
    monkeypatch.setitem(G.AGENTS, "reader", reader)
    monkeypatch.setitem(G.AGENTS, "explore", explore)
    other = Run(tmp_path, [says("탐색 결과")]).model
    run = Run(tmp_path, [calls(("explore", {"question": "q"})), says("답")], route="read", explore_model=other)
    assert run()["answer"] == "답"
    assert reader.models == [run.model] and explore.models == [other]
    assert "탐색 결과" in run.texts(1)[-1]


def test_explore_runs_once_per_turn(tmp_path):
    other = Run(tmp_path, [says("탐색 결과")]).model
    run = Run(tmp_path, [calls(("explore", {"question": "a"})), calls(("explore", {"question": "b"})), says("답")], route="read", explore_model=other)
    run()
    assert len(other.requests) == 1 and "탐색 상한" in run.texts(2)[-1]


@pytest.mark.parametrize("text, route", [("edit", "edit"), ("음... 모르겠다", "inspect")])
def test_route_is_read_from_text_when_the_server_has_no_structured_output(tmp_path, text, route):
    # Anything unreadable goes to the agent that cannot change files.
    run = Run(tmp_path, [says(text), calls(("list_files", {"path": "."})), says("답")])
    run.model.structured = False
    assert run()["route"] == route


def test_conversation_puts_the_record_next_to_the_request():
    history = [{"role": "user", "content": "하나"}, {"role": "assistant", "content": "둘"}]
    assert [(m.type, m.text) for m in conversation(history, "셋")] == [("human", "하나"), ("ai", "둘"), ("human", "셋")]
    assert conversation([], "셋", "수정한 파일: a.py")[-1].text.startswith("[koda 기록")


# --- 툴 가시화: run_task 가 extra_callbacks 를 config.callbacks 에 얹는다 (TUI 채널) ---

class _NoTracer:
    callbacks: list = []

    def __init__(self):
        self.turns: list = []

    def flush(self):
        pass

    def trace_url(self):
        return None

    @contextmanager
    def turn(self, name, task, session_id=""):
        rec = {"name": name, "task": task, "session_id": session_id}
        self.turns.append(rec)

        def done(answer, name=None):
            rec["answer"] = answer
            if name:
                rec["name"] = name

        yield SimpleNamespace(done=done)


def _dummy_settings(**overrides):
    from koda.config import ModelSettings
    values = dict(primary="local", local_api_key="x",
                  local_base_url="http://localhost:9", local_model="m",
                  fallback_enabled=False, openai_api_key="x",
                  openai_base_url="http://localhost:8", openai_model="o")
    values.update(overrides)
    return ModelSettings(**values)


def test_run_task_appends_extra_callbacks_without_touching_core(monkeypatch, tmp_path):
    """TUI 툴 가시화는 config.callbacks 채널로만 얹힌다(실행 코어·비노출 정책 무변경). 콜백 미전달(CLI 경로)이면 기존 동작 그대로다."""
    captured: dict = {}

    class _FakeGraph:
        async def ainvoke(self, state, config=None):
            captured["callbacks"] = list((config or {}).get("callbacks") or [])
            return {"answer": "완료", "route": "read"}

    async def no_title(task, answer="", settings=None):
        return "t"

    monkeypatch.setattr(G, "_build_graph", lambda *a, **k: _FakeGraph())
    monkeypatch.setattr(G, "build_model", lambda s: (object(), "local", None))
    monkeypatch.setattr(G, "_no_think", lambda m, s: m)
    monkeypatch.setattr(G, "agent_model", lambda m, *a, **k: m)
    monkeypatch.setattr(G, "make_vision_tools", lambda *a, **k: [])
    monkeypatch.setattr(G, "get_tracer", lambda: _NoTracer())
    monkeypatch.setattr(G, "make_title", no_title)

    settings = _dummy_settings()
    sentinel = object()

    asyncio.run(G.run_task("q", Workspace(tmp_path), lambda n, a: True, lambda t: None,
                           settings=settings, mcps_dir=None, extra_callbacks=[sentinel]))
    assert sentinel in captured["callbacks"]          # TUI 경로: 핸들러 주입됨

    asyncio.run(G.run_task("q", Workspace(tmp_path), lambda n, a: True, lambda t: None,
                           settings=settings, mcps_dir=None))
    assert sentinel not in captured["callbacks"]       # CLI 경로: 추가 없음(기존 동작)


def test_run_task_makes_title_after_answer_and_records_raw_io(monkeypatch, tmp_path):
    """trace_name 이 비어 있으면 답변까지 본 뒤 제목을 1회 짓고, trace 이름을 그 제목으로 확정한다. 입력·출력은 질의·답변 원문, run_id 는 session_id 로 실린다."""
    calls = []

    class _FakeGraph:
        async def ainvoke(self, state, config=None):
            return {"answer": "완료", "route": "read"}

    async def fake_title(task, answer="", settings=None):
        calls.append((task, answer))
        return "세션 제목"

    tracer = _NoTracer()
    monkeypatch.setattr(G, "_build_graph", lambda *a, **k: _FakeGraph())
    monkeypatch.setattr(G, "build_model", lambda s: (object(), "local", None))
    monkeypatch.setattr(G, "_no_think", lambda m, s: m)
    monkeypatch.setattr(G, "agent_model", lambda m, *a, **k: m)
    monkeypatch.setattr(G, "make_vision_tools", lambda *a, **k: [])
    monkeypatch.setattr(G, "get_tracer", lambda: tracer)
    monkeypatch.setattr(G, "make_title", fake_title)
    settings = _dummy_settings()

    r1 = asyncio.run(G.run_task("첫 질의", Workspace(tmp_path), lambda n, a: True, lambda t: None,
                                settings=settings, mcps_dir=None, run_id="sess1"))
    assert r1["title"] == "세션 제목" and calls == [("첫 질의", "완료")]   # 답변을 본 뒤 짓는다
    r2 = asyncio.run(G.run_task("둘째 질의", Workspace(tmp_path), lambda n, a: True, lambda t: None,
                                settings=settings, mcps_dir=None, run_id="sess1", trace_name=r1["title"]))
    assert r2["title"] == "세션 제목" and len(calls) == 1                  # 제목이 있으면 호출 없음
    assert tracer.turns == [{"name": "세션 제목", "task": "첫 질의", "session_id": "sess1", "answer": "완료"},
                            {"name": "세션 제목", "task": "둘째 질의", "session_id": "sess1", "answer": "완료"}]


def test_run_task_empty_title_names_trace_by_task_head(monkeypatch, tmp_path):
    """제목 생성이 빈 문자열(빈약한 대화)이면 결과 title 은 비고, trace 이름은 질의 앞부분으로 대신한다."""

    class _FakeGraph:
        async def ainvoke(self, state, config=None):
            return {"answer": "완료", "route": "read"}

    async def empty_title(task, answer="", settings=None):
        return ""

    tracer = _NoTracer()
    monkeypatch.setattr(G, "_build_graph", lambda *a, **k: _FakeGraph())
    monkeypatch.setattr(G, "build_model", lambda s: (object(), "local", None))
    monkeypatch.setattr(G, "_no_think", lambda m, s: m)
    monkeypatch.setattr(G, "agent_model", lambda m, *a, **k: m)
    monkeypatch.setattr(G, "make_vision_tools", lambda *a, **k: [])
    monkeypatch.setattr(G, "get_tracer", lambda: tracer)
    monkeypatch.setattr(G, "make_title", empty_title)

    r = asyncio.run(G.run_task("안녕 반가워", Workspace(tmp_path), lambda n, a: True, lambda t: None,
                               settings=_dummy_settings(), mcps_dir=None))
    assert r["title"] == ""
    assert tracer.turns[0]["name"] == "안녕 반가워"


def test_run_task_probes_vision_on_active_provider(monkeypatch, tmp_path):
    """비전 지원 탐색은 LOCAL 이 아니라 실제로 선택된 provider 의 base_url 을 본다."""
    seen = []

    class _FakeGraph:
        async def ainvoke(self, state, config=None):
            return {"answer": "완료", "route": "read"}

    monkeypatch.setattr(G, "_build_graph", lambda *a, **k: _FakeGraph())
    monkeypatch.setattr(G, "build_model", lambda s: (object(), "openai", None))
    monkeypatch.setattr(G, "_no_think", lambda m, s: m)
    monkeypatch.setattr(G, "agent_model", lambda m, *a, **k: m)
    monkeypatch.setattr(G, "make_vision_tools", lambda ws, model, props_url: seen.append(props_url) or [])
    monkeypatch.setattr(G, "get_tracer", lambda: _NoTracer())
    asyncio.run(G.run_task("q", Workspace(tmp_path), lambda n, a: True, lambda t: None,
                           settings=_dummy_settings(), mcps_dir=None, trace_name="t"))
    assert seen == ["http://localhost:8/props"]          # openai_base_url 기준(local 은 :9)


def _capture_extra_tools(monkeypatch, captured: dict):
    """Stub the graph build to record the extra_tools run_task assembles, with the usual run_task stubs."""

    class _FakeGraph:
        async def ainvoke(self, state, config=None):
            return {"answer": "완료", "route": "read"}

    def fake_build_graph(model, fast_model, ws, approver, on_token, on_phase, mcp_tools, *a, **k):
        captured["tools"] = list(mcp_tools)
        return _FakeGraph()

    monkeypatch.setattr(G, "_build_graph", fake_build_graph)
    monkeypatch.setattr(G, "build_model", lambda s: (object(), "openai", None))
    monkeypatch.setattr(G, "_no_think", lambda m, s: m)
    monkeypatch.setattr(G, "agent_model", lambda m, *a, **k: m)
    monkeypatch.setattr(G, "get_tracer", lambda: _NoTracer())


def test_run_task_puts_screen_tools_in_extra_tools(monkeypatch, tmp_path):
    """The three screen tools ride extra_tools next to analyze_image and the MCP tools, so every agent receives them."""
    captured: dict = {}
    _capture_extra_tools(monkeypatch, captured)
    asyncio.run(G.run_task("q", Workspace(tmp_path), lambda n, a: True, lambda t: None,
                           settings=_dummy_settings(), mcps_dir=None, trace_name="t",
                           mcp_tools=[_FakeTool("web_search_exa")]))
    names = [getattr(t, "name", "") for t in captured["tools"]]
    assert names == ["web_search_exa", "analyze_image", "parse_screen", "render_page", "screen_diff"]


def test_run_task_shares_the_vision_model_and_props_url(monkeypatch, tmp_path):
    """analyze_image and the screen tools get the same build_vision_model result; the /props probe follows VISION_BASE_URL when set."""
    captured: dict = {}
    _capture_extra_tools(monkeypatch, captured)
    vision_model, seen = object(), {}
    monkeypatch.setattr(G, "build_vision_model",
                        lambda s, fallback, provider="": seen.update(fallback=fallback, provider=provider) or vision_model)
    monkeypatch.setattr(G, "make_vision_tools",
                        lambda ws, model, props_url: seen.update(vision=(model, props_url)) or [])
    monkeypatch.setattr(G, "make_screen_tools",
                        lambda ws, model, props_url, methods=None: seen.update(screen=(model, props_url, methods)) or [])

    asyncio.run(G.run_task("q", Workspace(tmp_path), lambda n, a: True, lambda t: None,
                           settings=_dummy_settings(), mcps_dir=None, trace_name="t"))
    assert seen["fallback"] is not None                      # the fast model is the fallback
    assert seen["provider"] == "openai"                       # the provider build_model chose, not PRIMARY
    assert seen["vision"] == (vision_model, "http://localhost:8/props")
    assert seen["screen"] == (vision_model, "http://localhost:8/props", None)

    settings = _dummy_settings(vision_model="qwen-vl", vision_base_url="http://vision:7/v1",
                               vision_structured_method="json_schema")
    asyncio.run(G.run_task("q", Workspace(tmp_path), lambda n, a: True, lambda t: None,
                           settings=settings, mcps_dir=None, trace_name="t"))
    assert seen["vision"] == (vision_model, "http://vision:7/props")
    assert seen["screen"] == (vision_model, "http://vision:7/props", ("json_schema",))


def test_notice_about_the_model_is_shown_once(monkeypatch, tmp_path):
    captured: dict = {}
    _capture_extra_tools(monkeypatch, captured)
    monkeypatch.setattr(G, "build_model", lambda s: (object(), "local", None))
    monkeypatch.setattr(G, "match_local_server", lambda s: (s, G.Served(), "서버가 띄운 다른 모델을 쓴다"))
    monkeypatch.setattr(G, "_told", set())
    phases: list = []
    for _ in range(2):
        asyncio.run(G.run_task("q", Workspace(tmp_path), lambda n, a: True, lambda t: None, phases.append, settings=_dummy_settings(), trace_name="t"))
    assert phases == ["model:서버가 띄운 다른 모델을 쓴다"]

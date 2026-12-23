from __future__ import annotations

import asyncio
from typing import Literal, TypedDict
from uuid import uuid4

from langchain.tools import tool
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel

from ..artifacts import ArtifactStore
from ..checkpoint import Checkpoints
from ..config import DEFAULT_CONTEXT_BUDGET, MAX_OUTPUT_TOKENS, load_model_settings
from ..llm import (
    STRUCTURED_METHODS,
    Served,
    _no_think,
    agent_model,
    astructured,
    build_model,
    build_vision_model,
    coder_thinks,
    match_local_server,
    reply_limit,
    set_structured_method,
)
from ..mcp import load_mcp_tools
from ..memory import Memory
from ..project import Project, load_project
from ..prompts import load_prompt
from ..skills import load_skills
from ..tracing import get_tracer
from ..workspace import Workspace
from ..tools import with_own_names
from ..tools.screen import make_screen_tools
from ..tools.vision import make_vision_tools
from .recall import make_title
from .toollog import ToolLog
from .specs import AGENTS
from .streaming import _to_text, astream_agent
from .turn import ANSWERED, USED_A_TOOL, Check, Turn, settle
from .verify import verify_edit


_told: set[str] = set()     # notices about the model that this process has shown; they hold for every turn


class _Route(BaseModel):
    """라우팅 판정. 구조화 출력으로 형식을 강제한다. enum 밖 값은 생성될 수 없다."""

    # answer=워크스페이스 무관 일반 질의(지식 우선), read=파일 도구만, inspect=read-only 셸 조사, edit=파일 변경
    route: Literal["answer", "read", "inspect", "edit"]


class _State(TypedDict, total=False):
    task: str
    history: list      # 멀티턴 히스토리 [{"role","content"}]. user/assistant 최종답변만
    record: str        # what koda saw the previous turn do, told to the model next to the request
    route: str
    answer: str
    verdict: str
    verify_detail: str
    retries: int        # verify-fail 재시도 횟수
    empty_reason: str   # 빈 final 분류: no_content | length_truncation | unknown
    empty_retries: int  # 빈 응답 재시도 횟수


def _vision_methods(settings) -> tuple[str, ...] | None:
    """Structured-output methods for the vision model: VISION_STRUCTURED_METHOD alone when set, every method for auto, None keeps the global rule."""
    method = settings.vision_structured_method
    if not method:
        return None
    return STRUCTURED_METHODS if method == "auto" else (method,)


def conversation(history: list, task: str, record: str = "") -> list:
    """The messages a turn starts with. The record goes in front of the request because koda vouches for it, not the assistant."""
    messages = [(HumanMessage if m["role"] == "user" else AIMessage)(m["content"]) for m in history]
    return [*messages, HumanMessage(f"[koda 기록: 바로 앞 턴에서 실제로 실행된 것] {record}\n\n{task}" if record else task)]


def _build_graph(model, fast_model, ws: Workspace, approver, on_token, on_phase, mcp_tools,
                 memory_text="", store=None, explore_model=None, skills=(), context_budget=DEFAULT_CONTEXT_BUDGET,
                 mcp_auto_approve=(), tool_log=None, coder_model=None, project: Project | None = None,
                 max_output: int = MAX_OUTPUT_TOKENS):
    # explore 는 reader 와 다른 reasoning 예산을 쓸 수 있다 (미지정 시 reader 와 동일)
    explore_model = model if explore_model is None else explore_model
    # explore 위임 상한: 턴당 1회. reader↔explore 무한 핑퐁을 koda가 캡.
    explore_used = {"n": 0}
    tool_log = tool_log if tool_log is not None else ToolLog()   # 실제 실행 기록. 검증 증거와 도구 0회 게이트가 쓴다
    common = {"store": store, "context_budget": context_budget, "mcp_auto_approve": mcp_auto_approve, "project": project,
              "log": tool_log, "on_event": on_phase, "max_output": max_output}

    @tool
    async def explore(question: str) -> str:
        """읽기 전용 탐색 보조 에이전트에 위임한다. 여러 파일·문서를 훑어야 하는 넓은 탐색에
        쓰고, 결과는 요약으로 돌아온다. 단일 파일 확인은 직접 read_file 을 써라.

        Args:
            question: 탐색으로 알아내야 할 것 (구체적으로)
        """
        if explore_used["n"] >= 1:
            return "오류: 탐색 상한 도달. 지금까지 수집한 정보로 답하라."
        explore_used["n"] += 1
        on_phase("tool:explore(위임)")
        sub = AGENTS["explore"].build(explore_model, ws, approver, extra_tools=mcp_tools, **common)
        # 요약만 main 히스토리로. 탐색 과정(파일 덤프·검색 로그)은 서브에이전트 컨텍스트에 격리
        r = await astream_agent(sub, [HumanMessage(question)], lambda t: None)
        return r.answer or "오류: 탐색 실패(빈 응답). 직접 도구로 확인하라."

    async def route(state: _State, config):
        on_phase("route")
        # 멀티턴이면 직전 답변 일부를 맥락으로 제공한다. "방금 만든 파일에 추가해줘" 같은 지시를 이해하도록 한다.
        rtask = state["task"]
        hist = state.get("history") or []
        last_answer = next((m["content"] for m in reversed(hist) if m.get("role") == "assistant"), "")
        if last_answer:
            rtask = f"[직전 대화 맥락]\n{last_answer[-400:]}\n\n[분류할 현재 요청]\n{state['task']}"
        msgs = [SystemMessage(load_prompt("router")), HumanMessage(rtask)]
        r = await astructured(fast_model, _Route, msgs, config)    # 구조화 출력이 되면 형식 이탈이 불가능하다
        if r is not None:
            return {"route": r.route}
        resp = await fast_model.ainvoke(msgs, config=config)
        text = _to_text(resp.content).strip().lower()
        first = text.split()[0] if text.split() else ""
        for name in ("edit", "answer", "inspect", "read"):
            if first.startswith(name):
                return {"route": name}
        if "edit" in text and "read" not in text and "inspect" not in text:
            return {"route": "edit"}
        return {"route": "inspect"}   # 애매/malformed → 안전하게 inspect (reader 상위집합·read-only)

    def _turn(state: _State) -> Turn:
        return Turn(state["task"], conversation(state.get("history") or [], state["task"], state.get("record") or ""), tool_log)

    def _outcome(turn: Turn, result) -> dict:
        return {"answer": result.answer, "empty_reason": result.empty_reason if result.empty else "", "empty_retries": turn.objections.count(ANSWERED.name)}

    async def _respond(name: str, phase: str, extra_tools: list, state: _State, config, **build_kw):
        """읽기 전용 응답 노드 공통 본문. reader·investigator·answer 는 툴셋만 다르다."""
        on_phase(phase)
        agent = AGENTS[name].build(model, ws, approver, extra_tools=extra_tools, **{**common, **build_kw})
        turn = _turn(state)
        return _outcome(turn, await settle(agent, turn, [ANSWERED], on_token, on_phase, config))

    async def reader(state: _State, config):
        # 외부 참조 MCP(문서·웹검색)는 워크스페이스를 변경하지 않으므로 reader 에도 준다. 없으면 낡은 학습 지식으로 오답을 낸다.
        return await _respond("reader", "read", [*mcp_tools, explore], state, config, memory_text=memory_text, skills=skills)

    async def investigator(state: _State, config):
        # read-only 셸 조사 에이전트. reader 와 동일 배선(+mcp, +explore). 분기는 도구 권한 차이지 지식 접근 차이가 아니다.
        return await _respond("investigator", "inspect", [*mcp_tools, explore], state, config, memory_text=memory_text, skills=skills)

    async def answer(state: _State, config):
        # 워크스페이스 무관 일반 질의. 파일 도구·explore·스킬·프로젝트 규칙 없이 외부 참조(MCP)만 쥔다(도구 스키마·검색 지시가
        # 있으면 지식으로 답할 질문에도 검색 루프가 생긴다). 메모리는 준다: 사용자 자신에 대한 질문이 이 경로로 온다.
        return await _respond("answer", "answer", list(mcp_tools), state, config, memory_text=memory_text, project=None)

    async def coder(state: _State, config):
        """One agent does the whole edit: it looks, changes and checks in one conversation, and a failed verdict goes back into that conversation."""
        on_phase("edit")
        checkpoints = Checkpoints(ws.root)
        before = tool_log.checkpoint = await asyncio.to_thread(checkpoints.take)
        agent = AGENTS["coder"].build(coder_model or fast_model, ws, approver, extra_tools=[*mcp_tools, explore],
                                      memory_text=memory_text, skills=skills, **common)
        turn = _turn(state)

        async def verified(turn: Turn, result) -> str:
            on_phase("verify")
            try:
                changed, diff = await asyncio.to_thread(lambda: checkpoints.evidence(before, checkpoints.take(like=before), tool_log))
            except OSError as e:
                turn.verdict, turn.verify_detail = "unverified", f"변경 내용을 확인하지 못했다: {e}"
                return ""
            context = "\n".join(f"{m['role']}: {m['content'][-600:]}" for m in (state.get("history") or [])[-2:])
            turn.verdict, turn.verify_detail = await verify_edit(fast_model, turn, result.answer, changed, diff, on_phase, config,
                                                                 context=context, rules=project.rules if project else "")
            # A person's no is an answer, so the agent is not sent back to ask again.
            return load_prompt("coder_retry").format(detail=turn.verify_detail) if turn.verdict == "fail" and not tool_log.declined else ""

        result = await settle(agent, turn, [ANSWERED, USED_A_TOOL, Check("verify", verified, "edit")], on_token, on_phase, config)
        return {**_outcome(turn, result), "verdict": turn.verdict, "verify_detail": turn.verify_detail,
                "retries": turn.objections.count("verify")}

    g = StateGraph(_State)
    g.add_node("route", route)
    g.add_node("answer", answer)
    g.add_node("reader", reader)
    g.add_node("investigator", investigator)
    g.add_node("coder", coder)
    g.add_edge(START, "route")
    g.add_conditional_edges("route", lambda state: {"edit": "coder", "inspect": "investigator", "answer": "answer"}.get(state["route"], "reader"),
                            ["answer", "reader", "investigator", "coder"])
    # Only an edit is judged: a verdict is a gate on side effects, and judging prose costs a call without being reliable.
    for name in ("answer", "reader", "investigator", "coder"):
        g.add_edge(name, END)
    return g.compile()


async def run_task(
    task: str, ws: Workspace, approver, on_token,
    on_phase=None, settings=None, mcps_dir=None, history: list | None = None,
    mcp_tools: list | None = None, run_id: str | None = None,
    extra_callbacks: list | None = None, trace_name: str = "",
    tool_log: ToolLog | None = None, record: str = "",
) -> dict:
    """단일 턴 실행. mcps_dir 는 MCP 설정 폴더 목록(None 이면 로드 생략), history 는 멀티턴 맥락, mcp_tools 는 세션당 1회 로드해 재사용(캐시 prefix 유지), extra_callbacks 는 config.callbacks 에 추가로 얹는 핸들러(TUI 용), trace_name 은 세션 제목(비어 있으면 턴이 끝날 때 질의·답변으로 새로 짓는다), tool_log 는 호출자가 넘기면 취소·예외로 끝난 턴에서도 무엇이 실행됐는지 남는다, record 는 바로 앞 턴의 실행 기록."""
    on_phase = on_phase or (lambda p: None)
    settings = settings or load_model_settings()
    model, provider, _reason = build_model(settings)
    served = Served()
    if provider == "local":
        settings, served, said = match_local_server(settings)
        if said and said not in _told:
            _told.add(said)
            on_phase(f"model:{said}")
    elif settings.primary == "local":
        on_phase(f"model:로컬 서버가 응답하지 않아 클라우드 모델 {settings.openai_model} 로 보낸다")
    set_structured_method(settings.structured_method)  # 방식을 고정하면 탐색 왕복이 사라진다

    if mcp_tools is None:
        mcp_tools = []
        if mcps_dir:  # --no-mcp 또는 미지정이면 None → 외부 로드 자체를 생략
            try:
                mcp_tools = await load_mcp_tools(mcps_dir, on_log=lambda m: on_phase(f"mcp:{m}"), cwd=ws.root)
            except Exception as e:
                on_phase(f"mcp:로드 실패 {type(e).__name__}")

    fast_model = _no_think(model, settings)
    # 에이전트별 reasoning 예산 차등 적용(.env 재정의 가능). 무엇을 실어 보낼지는 endpoint 가 정한다.
    def agent(think: bool, budget: int):
        return agent_model(model, settings, provider, think, budget, served.engine)
    reader_model = agent(True, settings.thinking_budget_reader)
    explore_model = agent(True, settings.thinking_budget_explore)
    coder_model = agent(coder_thinks(settings, provider), settings.thinking_budget_coder)
    memory_text = Memory(ws.root).read()  # 영구 메모리 주입 (없으면 빈 문자열)
    skills = load_skills(ws.root)  # 워크스페이스 스킬 (없으면 빈 리스트)
    model_name = settings.local_model if provider == "local" else settings.openai_model
    project = load_project(ws.root, model_name)
    artifact_ns = run_id or uuid4().hex[:8]
    store = ArtifactStore(ws.root, artifact_ns)  # 절단 원문 보존
    # Image calls go to VISION_MODEL when set, else to the fast model. The /props probe looks at the server those
    # calls actually hit (VISION_BASE_URL, else the selected provider); a llama.cpp without mmproj then makes the
    # tools return a recoverable error string.
    vision_model = build_vision_model(settings, fast_model, provider)
    base_url = settings.vision_base_url or (settings.local_base_url if provider == "local" else settings.openai_base_url)
    props_url = base_url.rstrip("/").removesuffix("/v1") + "/props"
    extra_tools = [*with_own_names(mcp_tools), *make_vision_tools(ws, vision_model, props_url),
                   *make_screen_tools(ws, vision_model, props_url, _vision_methods(settings))]
    tracer = get_tracer()
    tool_log = tool_log if tool_log is not None else ToolLog()   # 이 턴의 실제 도구 실행 기록. 검증 증거·히스토리 요약에 쓴다
    graph = _build_graph(reader_model, fast_model, ws, approver, on_token, on_phase, extra_tools,
                         memory_text, store=store, explore_model=explore_model, skills=skills,
                         context_budget=settings.context_budget_tokens,
                         mcp_auto_approve=settings.mcp_auto_approve_set, tool_log=tool_log, coder_model=coder_model,
                         project=project, max_output=reply_limit(settings, model_name))
    # trace 하나 = 턴 하나. 이름은 세션 제목, 입력·출력은 질의와 답변 원문이며 graph 실행은 그 아래
    # 자식으로 매달린다. trace_name 이 비어 있으면 답변까지 본 뒤 제목을 짓고(내용이 빈약하면 빈 문자열)
    # 그 전 표시는 질의 앞부분으로 대신한다. run_id(세션 id)는 langfuse Sessions 묶음과
    # .koda/artifacts 상호참조(artifact_ns)에 함께 쓰인다.
    title = trace_name
    fallback_name = " ".join(task.split())[:15] or "koda"
    config = {"callbacks": [*tracer.callbacks, tool_log, *(extra_callbacks or [])], "run_name": task[:60],
              "metadata": {"provider": provider, "artifact_ns": artifact_ns}}
    with tracer.turn(title or fallback_name, task, session_id=run_id or "") as turn:
        final = await graph.ainvoke({"task": task, "history": history or [], "record": record}, config=config)
        answer = final.get("answer", "")
        if not title:
            try:
                title = await make_title(task, answer, settings)
            except asyncio.CancelledError:      # the answer is there, so stopping now only stops the work on its title
                asyncio.current_task().uncancel()
        turn.done(answer, name=title or fallback_name)
    tracer.flush()
    return {
        "final": answer,
        "title": title,
        "route": final.get("route"),
        "verdict": final.get("verdict"),
        "verify_detail": final.get("verify_detail", ""),
        # 빈 final 실패 계약: run 은 non-zero exit, chat 은 히스토리 저장 생략에 사용
        "empty_final": not answer.strip(),
        "empty_reason": final.get("empty_reason", ""),
        "empty_retries": final.get("empty_retries", 0),
        "retries": final.get("retries", 0),
        "tool_calls": len(tool_log.calls),
        "tool_summary": tool_log.summary(),
        "record": tool_log.digest(),
        "model": model_name,
        "provider": provider,
        "trace_url": tracer.trace_url(),
    }

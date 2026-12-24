"""run_task: what the settings turn into, and what the caller gets back."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from harness import ScriptedModel, calls, says
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tools import tool

import koda.agent.run as R
from koda.config import ModelSettings
from koda.memory import Memory
from koda.session import Session
from koda.workspace import Workspace


class Tracer:
    callbacks: list = []

    def __init__(self):
        self.turns = []

    def flush(self):
        pass

    def trace_url(self):
        return None

    @contextmanager
    def turn(self, name, task, session_id=""):
        rec = {"name": name, "task": task, "session_id": session_id, "answer": ""}
        self.turns.append(rec)
        yield SimpleNamespace(done=lambda answer, name="": rec.update(answer=answer, name=name or rec["name"]))


def settings(**kw):
    return ModelSettings(**{**dict(primary="local", local_api_key="x", local_base_url="http://localhost:9", local_model="m", fallback_enabled=False,
                                   openai_api_key="x", openai_base_url="http://localhost:8", openai_model="o"), **kw})


@pytest.fixture
def run(monkeypatch, tmp_path):
    """run(steps, task=..., **run_task arguments) with a scripted model in place of the server."""
    tracer, titles = Tracer(), []

    async def title(task, answer="", settings=None, model=None):
        titles.append((task, answer))
        return "세션 제목"

    monkeypatch.setattr(R, "get_tracer", lambda: tracer)
    monkeypatch.setattr(R, "make_title", title)
    monkeypatch.setattr(R, "_no_think", lambda m, s: m)
    monkeypatch.setattr(R, "agent_model", lambda m, *a, **k: m)

    def script(*steps, work=False, provider="openai"):
        go.model = ScriptedModel(steps=list(steps), work=work)
        monkeypatch.setattr(R, "build_model", lambda s, found: (go.model, provider, None))

    def go(*steps, task="질의", work=False, provider="openai", **kw):
        script(*steps, work=work, provider=provider)
        result = asyncio.run(R.run_task(task, Workspace(kw.pop("ws", tmp_path)), lambda n, a: True, lambda t: None, settings=kw.pop("settings", settings()), **kw))
        if session := kw.get("session"):
            session.transcript.end()        # SessionTurn does this when it has stored the turn
        return result

    go.tracer, go.titles, go.root, go.script = tracer, titles, tmp_path, script
    return go


def test_a_session_gets_its_title_once_and_every_turn_a_trace(run):
    session = Session(run.root, "s1")
    first = run(says("답"), task="첫 질의", session=session)
    session.title = first["title"]
    second = run(says("답 2"), task="둘째 질의", session=session)
    assert run.titles == [("첫 질의", "답")] and second["title"] == "세션 제목"
    assert run.tracer.turns == [{"name": "세션 제목", "task": "첫 질의", "session_id": "s1", "answer": "답"}, {"name": "세션 제목", "task": "둘째 질의", "session_id": "s1", "answer": "답 2"}]


def test_stray_words_are_corrected_in_what_is_stored_not_in_the_conversation(run, monkeypatch):
    async def judge(model, schema, messages, config=None):
        return schema(spots=[{"n": 1, "meaning": "", "fixed": "원인을 찾았다."}]) if "spots" in schema.model_fields else None

    monkeypatch.setattr("koda.agent.recall.astructured", judge)
    session = Session(run.root)
    r = run(calls(("read_file", {"path": "a.py"})), says("원인을找到了. 설정이 틀렸다"), session=session, task="원인이 뭐야?")
    assert (r["final"], r["written"]) == ("원인을 찾았다. 설정이 틀렸다", "원인을找到了. 설정이 틀렸다") and r["corrected"] == {r["written"]: r["final"]}
    assert session.transcript.last("ai").data["content"] == r["written"]         # the log is what the server has in its cache
    r = run(says("원인을找到了. 설정이 틀렸다"), session=session, task="Why?")
    assert r["final"] == r["written"]


def test_what_was_said_on_the_way_is_corrected_too(run, monkeypatch):
    async def judge(model, schema, messages, config=None):
        return schema(spots=[{"n": 1, "meaning": "", "fixed": "이제 파일을"}]) if "spots" in schema.model_fields else None

    monkeypatch.setattr("koda.agent.recall.astructured", judge)
    r = run(calls(("read_file", {"path": "a.py"}), text="좋다.\n现在 파일을 읽는다."), says("다 읽었다"), task="읽어줘")
    assert r["final"] == "다 읽었다" and r["corrected"] == {"现在 파일을 읽는다.": "이제 파일을 읽는다."}         # the word behind the spot came along and is cut off again

    async def judge_right(model, schema, messages, config=None):
        return schema(spots=[{"n": 1, "meaning": "", "fixed": "이제"}]) if "spots" in schema.model_fields else None

    monkeypatch.setattr("koda.agent.recall.astructured", judge_right)
    r = run(calls(("read_file", {"path": "a.py"}), text="좋다.\n现在 파일을 읽는다."), says("다 읽었다"), task="읽어줘")
    assert r["corrected"] == {"现在 파일을 읽는다.": "이제 파일을 읽는다."}


def test_title_is_tried_twice_at_most(run, monkeypatch):
    async def none(*a, **k):
        run.titles.append(1)
        return ""

    monkeypatch.setattr(R, "make_title", none)
    session = Session(run.root)
    for _ in range(3):
        r = run(says("답"), task="안녕 반가워", session=session)
    assert r["title"] == "" and len(run.titles) == 2 and run.tracer.turns[0]["name"] == "안녕 반가워"


def test_prompt_stays_the_same_through_a_session(run):
    session = Session(run.root)
    run(says("답"), session=session)
    (run.root / ".koda" / "memory").mkdir(parents=True)
    (run.root / ".koda" / "memory" / "semantic.md").write_text("- 테스트는 pytest\n")
    before = run.model.requests[0][0].content
    run(says("답"), session=session)
    assert run.model.requests[0][0].content == before          # what was remembered meanwhile is in the conversation; a new prompt would be read again as a whole
    session.save()
    run(says("답"), session=Session.load(run.root, session.id))
    assert run.model.requests[0][0].content == before          # not even a restart changes it
    run(says("답"), session=Session(run.root))
    assert "테스트는 pytest" in run.model.requests[0][0].content


def test_changed_rules_and_a_new_day_are_told_in_a_note(run, monkeypatch):
    session = Session(run.root)
    run(says("답"), session=session)
    before = run.model.requests[0][0].content
    (run.root / "AGENTS.md").write_text("커밋은 영어로")
    monkeypatch.setattr(R, "_today", lambda: "2031-01-02 (목요일, KST)")
    run(says("답"), session=session, task="커밋해줘")
    sent = run.model.requests[0]
    assert sent[0].content == before and "커밋은 영어로" in sent[-1].content and "2031-01-02" in sent[-1].content and sent[-1].content.endswith("커밋해줘")
    run(says("답"), session=session, task="또")
    assert run.model.requests[0][-1].content == "또"            # told once


def test_what_is_remembered_elsewhere_reaches_an_open_session(run):
    session, memory = Session(run.root), Memory(run.root)
    run(calls(("remember", {"text": "테스트는 make check 로 돌린다"})), says("답"), session=session)
    run(says("답"), session=session, task="또")
    assert run.model.requests[0][-1].content == "또"            # it has written that itself
    memory.remember("커밋 제목은 PROJ-번호 로 시작한다")           # /remember, or another session
    session.save()
    session = Session.load(run.root, session.id)
    run(says("답"), session=session, task="커밋해줘")
    said = run.model.requests[0][-1].content
    assert "기억이 바뀌었다" in said and "PROJ-번호" in said and "make check" in said and said.endswith("커밋해줘")
    memory.remember("커밋 제목은 영어로 쓴다", replaces="PROJ")
    run(says("답"), session=session, task="다시")
    assert "영어로 쓴다" in (said := run.model.requests[0][-1].content) and "PROJ" not in said
    run(says("답"), session=session, task="끝")
    assert run.model.requests[0][-1].content == "끝"


def test_a_session_that_is_continued_in_another_folder_is_told_so(run, tmp_path_factory):
    session = Session(run.root)
    run(says("답"), session=session)
    there = tmp_path_factory.mktemp("copy")
    copy = Session(there, session.id)
    copy.path.parent.mkdir(parents=True, exist_ok=True)
    session.save()
    for p in session.path.parent.glob(f"{session.id}.*"):
        (copy.path.parent / p.name).write_bytes(p.read_bytes())
    run(says("답"), session=Session.load(there, session.id), ws=there)
    assert f"작업 폴더: {there}" in run.model.requests[0][-1].content


def test_callbacks_of_the_caller_see_the_tools(run):
    seen = []

    class Watch(BaseCallbackHandler):
        def on_tool_start(self, serialized, input_str, **kw):
            seen.append(serialized["name"])

    r = run(calls(("list_files", {"path": "."})), says("비었다"), extra_callbacks=[Watch()])
    assert seen == ["list_files"] and r["tool_calls"] == 1 and r["final"] == "비었다" and r["verdict"] is None


def test_all_tools_reach_the_agent_under_names_of_their_own(run, monkeypatch):
    @tool
    def read_file(path: str) -> str:
        """of a server"""
        return path

    given = {}
    real = R.Agent
    monkeypatch.setattr(R, "Agent", lambda *a, **k: given.setdefault("agent", real(*a, **k)))
    run(says("답"), mcp_tools=[read_file])
    names = list(given["agent"].loop.calls.tools)
    assert {"read_file", "mcp_read_file", "run_command", "edit_file", "explore", "analyze_image", "parse_screen", "render_page", "screen_diff", "read_artifact"} <= set(names)


def test_images_go_to_the_provider_in_use(run, monkeypatch):
    seen, vision = {}, object()
    monkeypatch.setattr(R, "build_vision_model", lambda s, fallback, provider="": seen.update(provider=provider) or vision)
    monkeypatch.setattr(R, "make_vision_tools", lambda ws, model, url: seen.update(vision=(model, url)) or [])
    monkeypatch.setattr(R, "make_screen_tools", lambda ws, model, url, methods, ports: seen.update(screen=(model, url, methods), ports=ports()) or [])
    run(says("답"))
    assert seen == {"provider": "openai", "vision": (vision, "http://localhost:8/props"), "screen": (vision, "http://localhost:8/props", None), "ports": set()}


def test_vision_methods():
    assert R._vision_methods(settings()) is None
    assert R._vision_methods(settings(vision_structured_method="json_schema")) == ("json_schema",)
    assert len(R._vision_methods(settings(vision_structured_method="auto"))) == 2


def test_notice_about_the_model_is_shown_once(run, monkeypatch):
    from koda.llm import Served
    monkeypatch.setattr(R, "_told", set())
    monkeypatch.setattr(R, "match_local_server", lambda s, found: (s, Served(), "다른 모델을 쓴다"))
    phases = []
    for _ in range(2):
        run(says("답"), provider="local", on_phase=phases.append)
    assert phases.count("model:다른 모델을 쓴다") == 1


def test_explorer_works_apart_and_only_its_summary_comes_back(run):
    (run.root / "a.py").write_text("x = 1\n")
    r = run(calls(("explore", {"question": "a.py 에 뭐가 있나"})), calls(("read_file", {"path": "a.py"})), says("x = 1 하나다"), says("탐색 결과 x 하나다"))
    explorer, last = run.model.requests[1], run.model.requests[-1]
    assert r["final"] == "탐색 결과 x 하나다" and explorer[1].content == "a.py 에 뭐가 있나" and len(explorer) == 2
    assert [m.type for m in last] == ["system", "human", "ai", "tool"] and last[-1].content == "x = 1 하나다"


def test_compact_keeps_what_was_said(run):
    session = Session(run.root)
    (run.root / "big.txt").write_text("데이터 0123456789\n" * 300)
    run(*[calls(("read_file", {"path": "big.txt", "offset": i + 1})) for i in range(8)], says("모두 읽었고 문제는 없다"), task="함수 이름은 반드시 snake_case", session=session)
    before, after = asyncio.run(R.compact(session, Workspace(run.root), settings()))
    text = session.transcript.view()[0].content
    assert after < before / 2 and "함수 이름은 반드시 snake_case" in text and "read_file(big.txt, offset=1) →" in text
    run(says("답 2"), task="다음", session=session)
    sent = run.model.requests[0]
    assert "snake_case" in sent[1].content and sent[-1].content == "다음" and any("문제는 없다" in str(m.content) for m in sent)

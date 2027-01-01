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
from koda.toolnames import OWN_TOOLS
from koda.transcript import SUMMARY
from koda.workspace import Workspace


class Tracer:
    callbacks: list = []
    lacks_host = False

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
    return ModelSettings(**{**dict(primary="local", local_api_key="x", local_base_url="http://localhost:9", local_model="m",
                                   api_key="x", base_url="http://localhost:8", model="o"), **kw})


@pytest.fixture
def run(monkeypatch, tmp_path):
    """run(steps, task=..., **run_task arguments) with a scripted model in place of the server."""
    tracer, titles = Tracer(), []

    async def title(task, answer="", settings=None, model=None):
        titles.append((task, answer))
        return "세션 제목"

    monkeypatch.setattr(R, "get_tracer", lambda: tracer)
    monkeypatch.setattr(R, "make_title", title)

    def script(*steps):
        go.model = ScriptedModel(steps=list(steps), work=False)
        monkeypatch.setattr(R, "build_model", lambda *a, **k: go.model)

    def go(*steps, task="질의", **kw):
        script(*steps)
        result = asyncio.run(R.run_task(task, Workspace(kw.pop("ws", tmp_path)), kw.pop("approver", lambda n, a: True), lambda t: None, settings=kw.pop("settings", settings()), **kw))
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


def test_a_script_does_not_spend_a_call_naming_a_session(run):
    session = Session(run.root)
    result = run(says("답"), task="  첫   질의", session=session, generate_title=False)
    assert result["title"] == "" and result["final"] == "답"
    assert run.tracer.turns[0]["name"] == "첫 질의"
    session.title = "기존 제목"
    assert run(says("다음"), session=session, generate_title=False)["title"] == "기존 제목"
    assert run.titles == []


def test_a_session_that_a_script_has_begun_is_named_after_its_work(run):
    # Who goes on with it in a terminal says "commit that", and for good that was the name of the session.
    session = Session(run.root)
    session.add_turn("결제를 v3 로 옮겨줘", "옮겼습니다")
    with session.working():
        session.begin("커밋해줘")       # as SessionTurn does, so the turn that runs stands among them already
        run(says("커밋했습니다"), task="커밋해줘", session=session)
    assert run.titles == [("결제를 v3 로 옮겨줘\n\n커밋해줘", "커밋했습니다")]


def test_a_title_is_asked_for_until_there_is_one(run, monkeypatch):
    answers = iter(["", "로그인 수정"])

    async def title(*a, **k):
        run.titles.append(1)
        return next(answers)

    monkeypatch.setattr(R, "make_title", title)
    session = Session(run.root)
    for _ in range(3):
        session.title = run(says("답"), task="안녕 반가워", session=session)["title"]
    assert session.title == "로그인 수정" and len(run.titles) == 2 and run.tracer.turns[0]["name"] == "안녕 반가워"


def test_prompt_stays_the_same_through_a_session(run):
    session = Session(run.root)
    run(says("답"), session=session)
    Memory(run.root).remember("테스트는 pytest")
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
    (run.root / "AGENTS.md").write_bytes("커밋은 영어로".encode("cp949"))          # as an editor of Windows leaves it
    monkeypatch.setattr(R, "_today", lambda: "2031-01-02 (Thursday, UTC+0900)")
    run(says("답"), session=session, task="커밋해줘")
    sent = run.model.requests[0]
    assert sent[0].content == before and "커밋은 영어로" in sent[-1].content and "2031-01-02" in sent[-1].content and sent[-1].content.endswith("커밋해줘")
    run(says("답"), session=session, task="또")
    assert run.model.requests[0][-1].content == R.note_text("request_number", number=3) + "\n\n또"            # told once


def test_a_changed_memory_is_told_once(run):
    session, memory = Session(run.root), Memory(run.root)
    run(calls(("remember", {"text": "테스트는 make check 로 돌린다"})), says("답"), session=session)
    memory.remember("커밋 제목은 PROJ-번호 로 시작한다")           # /remember, or another session
    session.save()
    session = Session.load(run.root, session.id)
    run(says("답"), session=session, task="커밋해줘")
    said = run.model.requests[0][-1].content
    assert "[Memory]\n- 테스트는 make check 로 돌린다\n- 커밋 제목은 PROJ-번호" in said and "[Project rules]" not in said and said.endswith("커밋해줘")
    run(says("답"), session=session, task="끝")
    assert run.model.requests[0][-1].content == R.note_text("request_number", number=3) + "\n\n끝"


def test_the_agent_is_not_told_of_what_it_has_remembered_itself(run):
    # It answered to that, in front of what the user had asked.
    session, memory = Session(run.root), Memory(run.root)
    run(calls(("remember", {"text": "테스트는  make check 로 돌린다"})), says("답"), session=session)
    run(calls(("remember", {"text": "테스트는 make test 로 돌린다", "replaces": "make check"})), says("답"), session=session, task="바꿔줘")
    assert run.model.requests[0][-1].content == R.note_text("request_number", number=2) + "\n\n바꿔줘"
    run(calls(("remember", {"text": "", "replaces": "make test"})), says("답"), session=session, task="지워줘")
    assert run.model.requests[0][-1].content == R.note_text("request_number", number=3) + "\n\n지워줘" and not memory.items("project")
    run(says("답"), session=session, task="또")
    assert run.model.requests[0][-1].content == R.note_text("request_number", number=4) + "\n\n또"
    memory.remember("커밋 제목은 PROJ-번호 로 시작한다")
    run(says("답"), session=session, task="끝")
    assert "PROJ-번호" in run.model.requests[0][-1].content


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
    assert f"Working folder: {there}" in run.model.requests[0][-1].content


def test_callbacks_of_the_caller_see_the_tools(run):
    seen = []

    class Watch(BaseCallbackHandler):
        def on_tool_start(self, serialized, input_str, **kw):
            seen.append(serialized["name"])

    r = run(calls(("list_files", {"path": "."})), says("비었다"), extra_callbacks=[Watch()])
    assert seen == ["list_files"] and r["tool_calls"] == 1 and r["final"] == "비었다" and r["verdict"] is None


def test_all_tools_reach_the_agent(run, monkeypatch):
    @tool
    def mcp__docs__read_file(path: str) -> str:
        """of a server"""
        return path

    given = {}
    real = R.Agent
    monkeypatch.setattr(R, "Agent", lambda *a, **k: given.setdefault("agent", real(*a, **k)))
    run(says("답"), mcp_tools=[mcp__docs__read_file])
    assert set(given.pop("agent").loop.calls.tools) == OWN_TOOLS - {"skill", "run_readonly_command", "ask_user"} | {"mcp__docs__read_file"}
    run(says("답"), ask=lambda question, options: None)         # there is somebody to ask
    assert set(given["agent"].loop.calls.tools) == OWN_TOOLS - {"skill", "run_readonly_command"}


def test_images_go_to_the_provider_in_use(run, monkeypatch):
    seen, vision = {}, object()
    monkeypatch.setattr(R, "build_vision_model", lambda *a: vision)
    monkeypatch.setattr(R, "make_vision_tools", lambda ws, model: seen.update(vision=model) or [])
    monkeypatch.setattr(R, "make_screen_tools", lambda ws, model, ports: seen.update(screen=model, ports=ports()) or [])
    run(says("답"), settings=settings(primary="cloud"))
    assert seen == {"vision": vision, "screen": vision, "ports": set()}


@pytest.mark.parametrize("vision_model", ["", "another-model"])
def test_the_main_agent_and_its_helpers_share_the_available_screen_tools(run, monkeypatch, vision_model):
    from koda.llm import Served

    built, given = [], []
    monkeypatch.setattr(R, "match_local_server", lambda s: (s, Served("m", text_only=True), ""))
    monkeypatch.setattr(R, "build_vision_model", lambda s, tell: built.append(s.vision_model) or object())
    bind = ScriptedModel.bind_tools

    def capture(self, tools, **kw):
        if not kw:
            given.append({t.name for t in tools})
        return bind(self, tools, **kw)

    monkeypatch.setattr(ScriptedModel, "bind_tools", capture)
    run(calls(("explore", {"question": "look"})), says("found"),
        calls(("delegate", {"title": "part", "task": "inspect"})), says("checked"), says("done"),
        settings=settings(vision_model=vision_model), ask=lambda *a: False)
    assert len(given) == 3 and built == ([vision_model] if vision_model else [])
    for names in given:
        assert {"screen_diff", "render_page"} <= names
        assert names & {"parse_screen", "analyze_image"} == ({"parse_screen", "analyze_image"} if vision_model else set())
    assert given[0] == {t.name for t in R.tools_of(Session(run.root), Workspace(run.root), images=bool(vision_model))}


def test_the_agent_the_judge_and_the_small_calls_get_their_own_effort(tmp_path):
    chosen = ModelSettings(_env_file=None, model="gpt-5.6", api_key="k")
    _, models = asyncio.run(R._models(Session(tmp_path), chosen, lambda event: None))
    assert [m.reasoning_effort for m in (models.agent, models.judge, models.quick)] == ["medium", "low", "none"]


def test_notice_about_the_model_is_shown_once_in_a_session(run, monkeypatch):
    from koda.llm import Served
    monkeypatch.setattr(R, "match_local_server", lambda s: (s, Served(), "다른 모델을 쓴다"))
    phases, session = [], Session(run.root)
    for _ in range(2):
        run(says("답"), on_phase=phases.append, session=session)
    assert phases.count("model:다른 모델을 쓴다") == 1


def test_explorer_works_apart_and_only_its_summary_comes_back(run):
    (run.root / "a.py").write_text("x = 1\n")
    r = run(calls(("explore", {"question": "a.py 에 뭐가 있나"})), calls(("read_file", {"path": "a.py"})), says("x = 1 하나다"), says("탐색 결과 x 하나다"))
    explorer, last = run.model.requests[1], run.model.requests[-1]
    assert r["final"] == "탐색 결과 x 하나다" and explorer[1].content == "a.py 에 뭐가 있나" and len(explorer) == 2
    assert [m.type for m in last] == ["system", "human", "ai", "tool"] and last[-1].content.startswith("x = 1 하나다\n\n(koda: sub-agent · finished its work")


def test_the_agent_can_keep_for_the_next_session_how_a_command_is_run(run):
    (run.root / "dev").write_text("#!/bin/sh\n[ -n \"$PROFILE\" ] || exit 7\n")
    (run.root / "dev").chmod(0o755)
    way = "테스트는 `PROFILE=ci ./dev test` 로 돌린다"
    run(calls(("run_command", {"command": "./dev test"})), calls(("run_command", {"command": "PROFILE=ci ./dev test"})), calls(("remember", {"text": way})), says("통과했다"),
        settings=settings(koda_verify=False))
    hint = "`./dev test` ended with exit_code=7"
    assert [hint in str(request[-1].content) for request in run.model.requests[:4]] == [False, False, True, False]
    run(says("안녕하세요"), task="안녕")
    assert way in run.model.requests[0][0].content


def test_compact_keeps_what_was_said(run):
    session = Session(run.root)
    (run.root / "big.txt").write_text("데이터 0123456789\n" * 300)
    run(*[calls(("read_file", {"path": "big.txt", "offset": i + 1})) for i in range(8)], says("모두 읽었고 문제는 없다"), task="함수 이름은 반드시 snake_case", session=session)
    before, after = asyncio.run(R.compact(session, Workspace(run.root), settings()))
    text = session.transcript.view()[0].content
    assert after < before - 5000 and "함수 이름은 반드시 snake_case" in text and "문제는 없다" not in text
    run(says("답 2"), task="다음", session=session)
    sent = run.model.requests[0]
    assert "snake_case" in sent[1].content and sent[-1].content.endswith("다음") and "메모" in sent[-1].content and any("문제는 없다" in str(m.content) for m in sent)


def test_compact_keeps_the_last_answer_behind_a_note_and_leaves_a_short_talk_alone(run):
    session = Session(run.root)
    run(says("8080 입니다"), task="포트가 뭐야?", session=session)
    session.transcript.note("doubt", "Treat it as not confirmed")
    before, after = asyncio.run(R.compact(session, Workspace(run.root), settings()))
    assert before == after and session.transcript.last(SUMMARY) is None
    (run.root / "big.txt").write_text("데이터 0123456789\n" * 2000)
    run(*[calls(("read_file", {"path": "big.txt", "offset": 200 * i + 1})) for i in range(8)], says("문제는 없다"), session=session)
    session.transcript.note("doubt", "Treat it as not confirmed")
    before, after = asyncio.run(R.compact(session, Workspace(run.root), settings()))
    assert after < before and any("문제는 없다" in str(m.content) for m in session.transcript.view())


def test_a_folder_the_agent_has_renamed_itself_is_still_the_one_that_was_named(run):
    (run.root / "사진").mkdir()
    (run.root / "사진/바다.jpg").write_text("x")

    def nobody(name, args):
        return True
    nobody.auto = True
    run(calls(("run_command", {"command": "mv 사진 사진_2025"})), calls(("run_command", {"command": "cd 사진_2025 && mkdir jpg && mv 바다.jpg jpg/"})), says("했습니다."),
        task="사진 폴더 이름에 연도 붙이고 안에 있는 거 확장자별로 나눠줘", session=Session(run.root), approver=nobody)
    assert (run.root / "사진_2025/jpg/바다.jpg").exists()


def test_git_does_not_take_what_the_user_has_not_committed_when_nobody_is_asked(run):
    import subprocess
    git = lambda *args: subprocess.run(["git", "-C", str(run.root), "-c", "user.name=a", "-c", "user.email=a@a", *args], check=True, capture_output=True)
    data = run.root / "bookings.json"
    data.write_text("[1]\n")
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "first")
    data.write_text("[1, 2]\n")          # of the user, since then

    def nobody(name, args):
        return True
    nobody.auto = True
    shell = lambda command: calls(("run_command", {"command": command}))
    by_hand = calls(("edit_file", {"path": "bookings.json", "old": ", 99", "new": ""}))
    run(shell("echo '[1, 2, 99]' > bookings.json"), shell("git checkout bookings.json"), by_hand, says("고쳤습니다."),
        task="예약이 안 될 때가 있어. 고쳐줘", session=Session(run.root), approver=nobody)
    assert data.read_text() == "[1, 2]\n" and "There is uncommitted content from before this request in bookings.json" in run.model.requests[2][-1].text

from __future__ import annotations

import io
import sys
from types import SimpleNamespace

import pytest

import koda.cli as C
from koda.approvals import Scope
from koda.session import Session


def _result(final="답", **kw):
    return {"final": final, "verdict": None, "empty_final": not final, "tool_calls": 1, "title": "", **kw}


@pytest.fixture
def cli(monkeypatch, tmp_path):
    """Runs a koda command with a stand-in for the agent. cli(argv, stdin, steps) -> exit code"""
    given = []

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    def go(argv, steps, stdin="", terminal=False):
        steps = iter(steps)

        async def run_task(task, ws, approver, on_token, on_phase, **kw):
            given.append((task, kw))
            step = next(steps)
            return step(kw) if callable(step) else step

        async def nothing(*a, **k):
            return []

        monkeypatch.setattr(C, "run_task", run_task)
        monkeypatch.setattr(C, "_preflight_config", lambda **k: None)
        monkeypatch.setattr(C, "load_model_settings", lambda: SimpleNamespace(context_budget_tokens=28000, primary="local", local_base_url="http://x"))
        monkeypatch.setattr(C, "review_session", nothing)
        monkeypatch.setattr(sys, "stdin", (Terminal if terminal else io.StringIO)(stdin))
        return C.main([*argv, "--workspace", str(tmp_path), "--no-mcp"])

    go.given = given
    return go


@pytest.mark.parametrize("verdict, code", [("pass", 0), (None, 0), ("fail", 1), ("unverified", 3)])
def test_run_tells_scripts_how_it_ended(cli, verdict, code):
    assert cli(["run", "해줘"], [_result(verdict=verdict)]) == code


def test_run_that_breaks_says_what_was_done(cli, capsys):
    def broken(kw):
        kw["tool_log"].calls.append(("edit_file", "a.py", True, "수정함"))
        raise RuntimeError("x")

    def stopped(kw):
        raise KeyboardInterrupt

    assert cli(["run", "해줘"], [broken]) == 2
    assert "그때까지 한 일: 수정한 파일: a.py" in capsys.readouterr().err
    assert cli(["run", "해줘"], [stopped]) == 130


def test_chat_survives_a_stopped_turn_and_remembers_it(cli, tmp_path):
    def stopped(kw):
        kw["tool_log"].calls.append(("edit_file", "a.py", True, "수정함"))
        raise KeyboardInterrupt

    assert cli(["chat"], [stopped, _result("이어서 했다")], stdin="하나\n둘\n/undo\n/exit\n", terminal=True) == 0
    assert [t for t, _ in cli.given] == ["하나", "둘"]
    assert "수정한 파일: a.py" in cli.given[1][1]["session"].transcript.view()[0].text       # the next request goes with it
    saved = Session.load(tmp_path, Session.list_ids(tmp_path)[0])
    assert [t["task"] for t in saved.turns] == ["하나", "둘"]


@pytest.mark.parametrize("typed, answer", [("y\n", True), ("a\n", "first"), ("s\n", "second"), ("\n", False), ("n\n", False), ("", False), ("ㅛ\n", False)])
def test_questions_on_the_terminal(monkeypatch, capsys, typed, answer):
    offers = [Scope("commands", "`pytest …` 명령", (("pytest",),)), Scope("shell", "모든 셸 명령")]
    monkeypatch.setattr(sys, "stdin", io.StringIO(typed))
    got = C.TerminalAsk()("run_command", {"command": "pytest -q"}, offers)
    assert got == {"first": offers[0], "second": offers[1]}.get(answer, answer)
    asked = capsys.readouterr().err
    assert "$ pytest -q" in asked and "a 이번 세션 동안 `pytest …` 명령 허용" in asked


def test_dead_local_server_is_named_before_anything_runs(monkeypatch, capsys):
    from koda.config import ModelSettings
    settings = ModelSettings(_env_file=None, primary="local", local_base_url="http://127.0.0.1:9/v1")
    monkeypatch.setattr(C, "load_model_settings", lambda: settings)
    assert C._preflight_config(need_server=True) == 2
    assert C._preflight_config() is None                 # a conversation can wait until the server is up
    assert "http://127.0.0.1:9/v1" in capsys.readouterr().err


def test_retry_says_what_went_wrong():
    assert "연결 오류(RemoteProtocolError)" in C._format_phase("retry:RemoteProtocolError")
    assert "빈 응답" in C._format_phase("retry:no_content") and "도구를 쓰지 않고" in C._format_phase("retry:도구 미사용")


def test_input_typed_before_a_question_does_not_answer_it():
    import os
    import pty
    import threading
    import time

    master, slave = pty.openpty()
    got = []
    with os.fdopen(slave, "r") as terminal:
        old, sys.stdin = sys.stdin, terminal
        try:
            os.write(master, b"y\n")                 # left over from an earlier question
            time.sleep(0.1)
            t = threading.Thread(target=lambda: got.append(C.TerminalAsk()("run_command", {"command": "touch x"}, [])))
            t.start()
            time.sleep(0.5)
            assert got == []                        # it still waits for an answer
            os.write(master, b"\n")
            t.join(5)
        finally:
            sys.stdin = old
    os.close(master)
    assert got == [False]


def test_stopping_while_the_title_is_made_keeps_the_answer(monkeypatch, tmp_path):
    import asyncio

    import koda.agent.run as G
    from koda.config import ModelSettings
    from koda.workspace import Workspace

    from harness import ScriptedModel, says

    async def slow_title(*a, **k):
        await asyncio.sleep(30)

    monkeypatch.setattr(G, "make_title", slow_title)
    monkeypatch.setattr(G, "build_model", lambda s: (ScriptedModel(steps=[says("완료")], work=False), "openai", None))
    for name in ("_no_think", "agent_model", "build_vision_model"):
        monkeypatch.setattr(G, name, lambda m, *a, **k: m)

    async def go():
        settings = ModelSettings(_env_file=None, openai_api_key="x")
        task = asyncio.create_task(C._run_with_heartbeat(G.run_task("q", Workspace(tmp_path), lambda n, a: True, lambda t: None, settings=settings), lambda p: None))
        await asyncio.sleep(1.5)
        task.cancel()
        return await task

    result = asyncio.run(go())
    assert result["final"] == "완료" and result["stopped"]


def test_no_progress_line_under_an_open_question():
    import asyncio
    seen = []

    async def go(asking):
        async def work():
            await asyncio.sleep(0.25)
        await C._run_with_heartbeat(work(), seen.append, SimpleNamespace(asking=asking), interval=0.1)

    asyncio.run(go(True))
    assert seen == []
    asyncio.run(go(False))
    assert seen


def test_chat_looks_for_things_to_remember_when_it_ends(cli, monkeypatch, tmp_path, capsys):
    real = cli

    async def review(session, memory, settings=None):
        return [("project", "테스트는 make check")]

    def first(kw):
        monkeypatch.setattr(C, "review_session", review)
        return _result("답")

    assert real(["chat"], [first], stdin="하나\n/exit\n", terminal=True) == 0
    assert "기억(project): 테스트는 make check" in capsys.readouterr().err

    async def stopped(*a, **k):
        raise KeyboardInterrupt

    def second(kw):
        monkeypatch.setattr(C, "review_session", stopped)
        return _result("답")

    assert real(["chat"], [second], stdin="하나\n/exit\n", terminal=True) == 0         # leaving out the review loses nothing
    assert all(Session.load(tmp_path, i).turns for i in Session.list_ids(tmp_path))


def test_run_keeps_a_session_that_can_go_on(cli, tmp_path, capsys):
    assert cli(["run", "하나"], [_result("첫 답")]) == 0
    [name] = Session.list_ids(tmp_path)
    assert name in capsys.readouterr().out
    assert cli(["run", "둘", "--resume", name], [_result("둘째 답")]) == 0
    assert [t["task"] for t in Session.load(tmp_path, name).turns] == ["하나", "둘"] and cli.given[1][1]["session"].id == name
    assert cli(["run", "셋", "--resume", "nothere"], []) == 2


def test_batch_ends_when_it_is_stopped(cli):
    def stopped(kw):
        raise KeyboardInterrupt

    assert cli(["chat"], [_result("답"), stopped, _result("답")], stdin="하나\n둘\n셋\n") == 130
    assert [t for t, _ in cli.given] == ["하나", "둘"]


def test_text_that_does_not_count_is_marked_in_plain_output(capsys):
    r = C.MarkdownStreamRenderer(use_rich=False)
    r.on_token("절반만 온 답")
    r.on_phase("retry:RemoteProtocolError")
    r.on_token("온전한 답")
    out = capsys.readouterr().out
    assert out.index("절반만") < out.index("버리고 다시") < out.index("온전한 답")


def test_chat_undo_names_the_way_on(tmp_path, capsys):
    from koda.session import Session
    session = Session(tmp_path)
    session.add_turn("하나", "답", "pass", undo={"why": "스냅샷 저장소를 읽을 수 없다"})
    C._undo(session)
    said = capsys.readouterr().err
    assert "스냅샷 저장소를 읽을 수 없다" in said and "/undo skip" in said
    C._undo(session, "skip")
    C._undo(session)
    assert "되돌릴 수정이 없습니다" in capsys.readouterr().err

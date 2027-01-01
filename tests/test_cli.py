from __future__ import annotations

import io
import os
import re
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest

import koda.cli as C
from koda.approvals import Scope
from koda.config import ModelSettings
from koda.facts import names
from koda.session import Session


def _result(final="답", **kw):
    return {"final": final, "verdict": None, "empty_final": not final, "tool_calls": 1, "title": "", **kw}


@pytest.fixture
def cli(monkeypatch, tmp_path):
    """Runs a koda command with a stand-in for the agent. cli(argv, steps, stdin) -> exit code. A step is a result or a function of what run_task was given."""
    given = []

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    def go(argv, steps, stdin="", terminal=False, screen=False):
        steps = iter(steps)

        async def run_task(task, ws, approver, on_token, on_phase, **kw):
            kw.update(approver=approver, on_token=on_token, on_phase=on_phase)
            given.append((task, kw))
            step = next(steps)
            return step(kw) if callable(step) else step

        async def nothing(*a, **k):
            return []

        monkeypatch.setattr(C, "run_task", run_task)
        monkeypatch.setattr(C, "_preflight_config", lambda **k: None)
        settings = ModelSettings(_env_file=None, context_budget_tokens=28000, primary="local", local_base_url="http://x")
        monkeypatch.setattr(C, "load_model_settings", lambda: settings)
        monkeypatch.setattr(C, "review_session", nothing)
        monkeypatch.setattr(sys, "stdin", (Terminal if terminal else io.StringIO)(stdin) if isinstance(stdin, str) else stdin)
        if screen:      # stdout and stderr in the order in which a terminal gets them, with the answer drawn by Rich
            monkeypatch.setattr(C, "_use_rich_renderer", lambda: True)
            monkeypatch.setattr(sys, "stderr", sys.stdout)
        return C.main([argv[0], "--workspace", str(tmp_path), "--no-mcp", *argv[1:]])

    go.given = given
    return go


@pytest.mark.parametrize("terminal", [True, False])
def test_session_titles_follow_the_interactive_stream(cli, monkeypatch, terminal):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal)
    assert cli(["run", "요청"], [_result()], terminal=not terminal) == 0
    assert cli(["chat"], [_result()], stdin="요청\n", terminal=not terminal) == 0
    assert [kw["generate_title"] for _, kw in cli.given] == [terminal, not terminal]


@pytest.mark.parametrize("verdict, code", [("pass", 0), (None, 0), ("fail", 1), ("unverified", 3)])
def test_run_tells_scripts_how_it_ended(cli, verdict, code):
    assert cli(["run", "해줘"], [_result(verdict=verdict)]) == code


@pytest.mark.parametrize("verdicts, code", [(["pass", "unverified", None], 3), (["unverified", "fail", "pass"], 1), (["pass", "pass"], 0)])
def test_a_batch_tells_scripts_the_worst_that_happened(cli, verdicts, code):
    lines = "".join(f"요청 {i}\n" for i in range(len(verdicts)))
    assert cli(["chat"], [_result(verdict=v) for v in verdicts], stdin=lines) == code
    assert len(cli.given) == len(verdicts)              # a verdict stops nothing
    assert cli(["chat"], [_result(verdict=v) for v in verdicts], stdin=lines, terminal=True) == 0          # a person has seen it


def test_answers_of_a_batch_stay_apart(cli, capsys):
    def says(words):
        def step(kw):
            kw["on_token"](words)
            return _result(words)
        return step

    assert cli(["chat"], [says("하나 끝."), says("## 둘")], stdin="하나\n둘\n") == 0
    assert capsys.readouterr().out == "하나 끝.\n\n## 둘\n\n"


@pytest.mark.parametrize("when, code, kept", [
    ("during the answer", 130, []),
    ("after the answer", 130, ["먼저 설정부터 보면"]),
    ("nobody stops it", 0, ["먼저 설정부터 보면", "답", "답"]),
])
def test_reader_of_the_pipe_that_is_gone_does_not_undo_a_turn(cli, tmp_path, monkeypatch, capsys, when, code, kept):
    # Ctrl+C ends `tee` as well as the turn, and `head` leaves when it has enough.
    ours, theirs = os.pipe()

    def step(kw):
        kw["on_token"]("먼저 설정부터 보면")
        os.close(ours)
        if when == "during the answer":
            raise KeyboardInterrupt
        return _result("먼저 설정부터 보면", stopped=when == "after the answer")

    pipe = open(theirs, "w", encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", pipe)
    assert cli(["chat"], [step, _result("답"), _result("답")], stdin="하나\n둘\n셋\n") == code        # what was asked for is done all the same
    with suppress(OSError):
        pipe.close()
    assert ("남은 요청은 실행하지 않습니다" in capsys.readouterr().err) is (code == 130)
    assert [t["answer"] for name in Session.list_ids(tmp_path) for t in Session.load(tmp_path, name).turns] == kept


@pytest.mark.parametrize("argv, stop, code, answer", [(["run", "하나"], True, 130, ""), (["chat"], True, 130, ""), (["run", "하나"], False, 0, "먼저 설정부터 보면")])
def test_a_turn_is_stored_when_nobody_reads_what_koda_says_about_it(cli, tmp_path, monkeypatch, argv, stop, code, answer):
    # koda run ... 2>&1 | tee log: Ctrl+C ends tee, and with it both stdout and stderr
    ours, theirs = os.pipe()

    def step(kw):
        kw["tool_log"].calls.append(("edit_file", "a.py", True, "Edited: a.py:1"))
        kw["on_token"]("먼저 설정부터 보면")
        os.close(ours)
        if stop:
            raise KeyboardInterrupt
        return _result("먼저 설정부터 보면", stopped=True)        # it came while the title was made

    pipe = open(theirs, "w", encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", pipe)
    monkeypatch.setattr(sys, "stderr", pipe)
    assert cli(argv, [step], stdin="하나\n둘\n") == code
    pipe.close()            # as Python does when it ends. What nobody has taken would make 120 of the exit code
    session = Session.load(tmp_path, Session.list_ids(tmp_path)[0])
    assert session.turns[-1]["answer"] == answer and (names(session.turns[-1].get("ended")) == {"end_stopped"}) is stop and session.turns[-1]["record"] == "changed files: a.py" and len(session.turns) == 1


def test_a_conversation_nobody_can_read_any_more_ends(cli, tmp_path, monkeypatch):
    ours, theirs = os.pipe()

    def step(kw):
        os.close(ours)
        kw["tool_log"].calls.append(("edit_file", "a.py", True, "Edited: a.py:1"))
        raise KeyboardInterrupt

    pipe = open(theirs, "w", encoding="utf-8")
    monkeypatch.setattr(sys, "stderr", pipe)
    with pytest.raises(BrokenPipeError):        # at the next prompt. koda would otherwise wait there without a sign
        cli(["chat"], [step], stdin="하나\n둘\n", terminal=True)
    pipe.close()
    assert [t["task"] for t in Session.load(tmp_path, Session.list_ids(tmp_path)[0]).turns] == ["하나"]


def test_an_empty_answer_in_a_batch_is_a_failure(cli):
    assert cli(["chat"], [_result("", empty_reason="no_content"), _result(verdict="unverified")], stdin="하나\n둘\n") == 1


def test_a_full_disk_at_the_end_of_a_turn_does_not_end_the_chat(cli, tmp_path, monkeypatch, capsys):
    from koda.memory import Memory
    save, disk = Session.save, {"full": True}

    def sometimes(self):
        if disk["full"] and not (self and self.begun):          # the turn could begin
            raise OSError(28, "No space left on device")
        return save(self)

    def odd(self):
        raise UnicodeDecodeError("utf-8", b"\xc7", 0, 1, "invalid start byte")

    def second(kw):
        disk["full"] = False
        raise KeyboardInterrupt         # stopped before anything was done, so there is nothing to save

    monkeypatch.setattr(Session, "save", sometimes)
    monkeypatch.setattr(Memory, "told", odd)
    monkeypatch.setattr(Memory, "remember", lambda *a: sometimes(None))
    assert cli(["chat"], [_result("답"), second], stdin="하나\n/remember 표로\n/memory\n둘\n/exit\n", terminal=True) == 0
    said = capsys.readouterr().err
    assert "세션에 저장하지 못했습니다" in said and "기억하지 못했습니다" in said and "메모리를 읽지 못했습니다" in said and "세션 저장됨" in said
    assert [t["task"] for t in Session.load(tmp_path, Session.list_ids(tmp_path)[0]).turns] == ["하나"]


def test_run_that_breaks_says_what_was_done(cli, capsys):
    def broken(kw):
        kw["tool_log"].calls.append(("edit_file", "a.py", True, "Edited: a.py:1"))
        raise RuntimeError("x")

    def stopped(kw):
        raise KeyboardInterrupt

    assert cli(["run", "해줘"], [broken]) == 2
    assert "그때까지 한 일: 수정한 파일: a.py" in capsys.readouterr().err
    assert cli(["run", "해줘"], [stopped]) == 130


def test_chat_survives_a_stopped_turn_and_remembers_it(cli, tmp_path):
    def stopped(kw):
        kw["tool_log"].calls.append(("edit_file", "a.py", True, "Edited: a.py:1"))
        raise KeyboardInterrupt

    assert cli(["chat"], [stopped, _result("이어서 했다")], stdin="하나\n둘\n/undo\n/exit\n", terminal=True) == 0
    assert [t for t, _ in cli.given] == ["하나", "둘"]
    assert "changed files: a.py" in cli.given[1][1]["session"].transcript.view()[0].text       # the next request goes with it
    saved = Session.load(tmp_path, Session.list_ids(tmp_path)[0])
    assert [t["task"] for t in saved.turns] == ["하나", "둘"]


def test_chat_carries_out_no_command_with_words_it_cannot_use(cli, tmp_path, capsys):
    assert cli(["chat"], [_result("했다")], stdin="하나\n/undo 두 개\n/compact 해줘\n/exit\n", terminal=True) == 0
    said = capsys.readouterr().err
    assert "/undo 뒤에는 skip 만" in said and "/compact 는 뒤에 적은 말을" in said and "되돌릴" not in said and "대화를 줄였습니다" not in said


@pytest.mark.parametrize("begun", [True, False])
def test_a_second_ctrl_c_does_not_keep_what_hangs(cli, tmp_path, begun):
    # It breaks off the agent, which was about to stop the command. What runs before the agent has the request is of an earlier turn, and an answer may have said that it goes on.
    from koda import proc

    def pressed_twice(kw):
        session = kw["session"]
        session.jobs._keep(proc.Command("sleep 38.61", ["sleep", "38.61"], tmp_path, dict(os.environ)), background=False)
        if begun:
            session.transcript.user("하나")
        raise KeyboardInterrupt

    assert cli(["chat"], [pressed_twice, _result("답")], stdin="하나\n둘\n/exit\n", terminal=True) == 0
    left = cli.given[0][1]["session"].jobs.running()
    for job in left:
        os.killpg(job.command.pid, 9)
    assert len(left) == (not begun)


@pytest.mark.parametrize("typed, answer", [("y\n", True), ("a\n", "first"), ("s\n", "second"), ("\n", False), ("n\n", False), ("", False), ("ㅛ\n", False)])
def test_questions_on_the_terminal(monkeypatch, capsys, typed, answer):
    offers = [Scope("commands", "`pytest …` 명령", (("pytest",),)), Scope("shell", "모든 셸 명령")]
    monkeypatch.setattr(sys, "stdin", io.StringIO(typed))
    got = C.TerminalAsk()("run_command", {"command": "pytest -q"}, offers, threading.Event())
    assert got == {"first": offers[0], "second": offers[1]}.get(answer, answer)
    asked = capsys.readouterr().err
    assert "$ pytest -q" in asked and "a 이번 세션 동안 `pytest …` 명령 허용" in asked and ("--yolo 없이" in asked) == (typed == "")          # nobody can answer


def test_dead_local_server_is_named_before_anything_runs(monkeypatch, capsys):
    settings = ModelSettings(_env_file=None, primary="local", local_base_url="http://127.0.0.1:9/v1")
    monkeypatch.setattr(C, "load_model_settings", lambda: settings)
    assert C._preflight_config(need_server=True) == 2
    assert C._preflight_config() is None                 # a conversation can wait until the server is up
    assert "http://127.0.0.1:9/v1" in capsys.readouterr().err


def test_a_setting_that_is_gone_is_named_once_at_the_start(cli, monkeypatch, capsys):
    monkeypatch.setenv("FALLBACK_ENABLED", "true")
    assert cli(["run", "해줘"], [_result()]) == 0 and capsys.readouterr().err.count("FALLBACK_ENABLED") == 1


def test_a_first_start_says_what_is_missing(monkeypatch, capsys):
    assert C._preflight_config() == 2
    said = capsys.readouterr().err
    assert "DEEPSEEK_API_KEY" in said and "PRIMARY=local" in said           # both ways to set koda up
    monkeypatch.setenv("MODEL", "my-finetune")
    assert C._preflight_config() == 2 and "OPENAI_BASE_URL" in capsys.readouterr().err


def test_an_event_is_put_into_words():
    assert "답이 끊겨" in C._format_phase("lost:cut") and "오류(503)" in C._format_phase("lost:503") and C._format_phase("todo:1/2:화면") == "☐ 할 일 1/2 · 지금: 화면"
    assert "오류" not in "".join(C._format_phase(f"sent_back:{check}") for check in ("empty", "language", "job"))       # nothing went wrong
    src = Path(C.__file__).parent
    sent = {m for p in src.rglob("*.py") for m in re.findall(r"on_phase\(\"((?:wait|note|lost):\w+)\"", p.read_text())}
    assert sent and all(C._format_phase(event) != f"· {event.partition(':')[2]}" for event in sent)        # each has its words


def test_input_typed_before_a_question_does_not_answer_it():
    import os
    import pty
    import time

    master, slave = pty.openpty()
    got = []
    with os.fdopen(slave, "r") as terminal:
        old, sys.stdin = sys.stdin, terminal
        try:
            os.write(master, b"y\n")                 # left over from an earlier question
            time.sleep(0.1)
            t = threading.Thread(target=lambda: got.append(C.TerminalAsk()("run_command", {"command": "touch x"}, [], threading.Event())))
            t.start()
            time.sleep(0.5)
            assert got == []                        # it still waits for an answer
            assert "touch x" in os.read(master, 4096).decode()          # and stands where they type: what koda says goes into a file here
            os.write(master, b"\n")
            t.join(5)
        finally:
            sys.stdin = old
    os.close(master)
    assert got == [False]


def test_a_request_typed_before_a_question_waits_for_its_turn(cli, capsys):
    import os
    import pty
    import time

    master, slave = pty.openpty()
    answers = []

    def type(text):
        os.write(master, text.encode())
        time.sleep(0.2)

    def first(kw):
        type("y\n둘\n절반")                    # an answer that came too late for an earlier question, the next request, and the beginning of another
        threading.Timer(0.5, type, ["y\n"]).start()
        answers.append(kw["approver"]("run_command", {"command": "touch x"}))
        threading.Timer(1.0, type, ["/exit\n"]).start()
        return _result("답")

    with os.fdopen(slave, "r") as terminal:
        threading.Timer(0.3, type, ["하나\n"]).start()
        assert cli(["chat"], [first, _result("답")], stdin=terminal) == 0
    os.close(master)
    assert answers == [True] and [t for t, _ in cli.given] == ["하나", "둘"] and "» 둘" in capsys.readouterr().err


def test_an_answer_koda_takes_back_is_not_in_plain_output(tmp_path, monkeypatch, capsys):
    import koda.agent.run as G
    from test_wire import Server, call, chunk, text

    writes = [*text("이제 씁니다.")[:1], *call("write_file", '{"path": "a.py", "content": "x"}'), chunk(finish="tool_calls")]
    server = Server([text("a.py 를 修正 합니다."), writes, text("파일을 만들었습니다.")])
    settings = ModelSettings(_env_file=None, primary="local", local_base_url=server.url, local_model="m", structured_method="json_schema")
    monkeypatch.setattr(C, "load_model_settings", lambda: settings)
    monkeypatch.setattr(G, "load_model_settings", lambda: settings)
    try:
        assert C.main(["run", "고쳐줘", "--yolo", "--no-mcp", "--workspace", str(tmp_path)]) == 0
    finally:
        server.http.shutdown()
        server.http.server_close()
    out = capsys.readouterr().out
    assert out.startswith("이제 씁니다.\n\n파일을 만들었습니다.\n\n--- 세션")


def test_stopping_while_the_title_is_made_keeps_the_answer(monkeypatch, tmp_path):
    import asyncio

    import koda.agent.run as G
    from koda.workspace import Workspace

    from harness import ScriptedModel, says

    async def slow_title(*a, **k):
        await asyncio.sleep(30)

    monkeypatch.setattr(G, "make_title", slow_title)
    monkeypatch.setattr(G, "build_model", lambda *a, **k: ScriptedModel(steps=[says("완료")]))

    async def go():
        settings = ModelSettings(_env_file=None, api_key="x")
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


def test_a_run_in_a_terminal_looks_for_what_is_worth_keeping(cli, monkeypatch, capsys):
    async def review(session, memory, settings=None):
        return [("project", "커밋 메시지는 'relay: ' 로 시작한다")]

    def step(kw):
        monkeypatch.setattr(C, "review_session", review)
        return _result("고쳤다")

    assert cli(["run", "고쳐줘"], [step]) == 0 and "기억" not in capsys.readouterr().err             # a script would wait for it
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    assert cli(["run", "고쳐줘"], [step]) == 0 and "기억(project): 커밋 메시지는" in capsys.readouterr().err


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


def test_batch_ends_at_a_request_that_fails(cli, capsys):
    def broken(kw):
        raise RuntimeError("server gone")

    assert cli(["chat"], [_result("답"), broken, _result("답")], stdin="하나\n둘\n셋\n") == 2         # as koda run does
    assert [t for t, _ in cli.given] == ["하나", "둘"] and "남은 요청은 실행하지 않습니다" in capsys.readouterr().err
    assert cli(["chat"], [broken, _result("답")], stdin="하나\n둘\n", terminal=True) == 0         # a person sees it and goes on
    assert [t for t, _ in cli.given[2:]] == ["하나", "둘"]


def test_batch_ends_too_when_the_stop_comes_after_the_answer(cli, tmp_path):
    assert cli(["chat"], [_result("답", stopped=True), _result("답")], stdin="하나\n둘\n") == 130      # stopped while the session got its title
    assert [t for t, _ in cli.given] == ["하나"]
    assert [t["answer"] for t in Session.load(tmp_path, Session.list_ids(tmp_path)[0]).turns] == ["답"]


class Typed:
    """A terminal: lines, and what happens instead of one."""

    def __init__(self, *lines):
        self._lines = iter(lines)

    def isatty(self):
        return True

    def readline(self):
        line = next(self._lines, "")
        if callable(line):
            line = line()
        if isinstance(line, BaseException):
            raise line
        return line


def test_ctrl_c_at_the_prompt_does_not_end_the_chat(cli, capsys):
    assert cli(["chat"], [_result("답")], stdin=Typed(KeyboardInterrupt(), "하나\n", KeyboardInterrupt(), "/exit\n")) == 0
    assert [t for t, _ in cli.given] == ["하나"] and "/exit" in capsys.readouterr().err
    piped = Typed("하나\n", KeyboardInterrupt(), "둘\n")
    piped.isatty = lambda: False
    assert cli(["chat"], [_result("답")], stdin=piped) == 130


def test_ctrl_c_while_servers_connect_ends_koda_without_a_traceback(monkeypatch, tmp_path):
    async def slow(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(C, "load_mcp_tools", slow)
    monkeypatch.setattr(C, "_preflight_config", lambda **k: None)
    assert C.main(["chat", "--workspace", str(tmp_path)]) == 130


@pytest.mark.parametrize("errors", ["strict", "surrogateescape"])        # a Korean locale, and the C locale
def test_a_broken_character_in_the_input_ends_nothing(cli, tmp_path, errors):
    raw = "하나\n".encode() + "둘".encode()[:2] + b" x\n" + "셋\n".encode()
    assert cli(["chat"], [_result("답")] * 3, stdin=io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8", errors=errors)) == 0
    assert [t for t, _ in cli.given] == ["하나", "\ufffd x", "셋"]
    assert len(Session.load(tmp_path, Session.list_ids(tmp_path)[0]).turns) == 3


def test_run_takes_a_task_with_a_broken_character(cli, tmp_path):
    assert cli(["run", "\udceb 고쳐줘"], [_result("답")]) == 0          # how Python hands over a byte that is no UTF-8
    assert Session.load(tmp_path, Session.list_ids(tmp_path)[0]).turns[0]["task"] == "\ufffd 고쳐줘"


def test_session_that_was_only_opened_is_not_written_back(cli, monkeypatch, tmp_path):
    async def compact(*a, **k):
        return 0, 0             # small numbers, should they ever be taken for the number of turns

    monkeypatch.setattr(C, "compact", compact)
    session = Session(tmp_path)
    session.add_turn("월요일", "답")
    session.save()

    def meanwhile():        # another window goes on with it
        other = Session.load(tmp_path, session.id)
        other.add_turn("화요일", "답")
        other.save()
        return "/exit\n"

    assert cli(["chat", "--resume", session.id], [], stdin=Typed("/compact\n", meanwhile)) == 0
    assert [t["task"] for t in Session.load(tmp_path, session.id).turns] == ["월요일", "화요일"]


def test_question_stands_below_what_was_written_before_it(cli, capsys):
    def step(kw):
        kw["on_token"]("그래서 설치가 필요합니다.")
        assert kw["approver"]("run_command", {"command": "npm install x"}) is True
        kw["on_token"]("설치했습니다.")
        return _result("설치했습니다.")

    assert cli(["run", "해줘"], [step], stdin="y\n", screen=True) == 0
    out = capsys.readouterr().out
    assert out.index("그래서") < out.index("[승인 필요]") < out.index("설치했습니다.")
    assert out.count("그래서") == out.count("설치했습니다.") == 1


@pytest.mark.parametrize("end, code, said", [(RuntimeError("server gone"), 2, "실행 실패"), (KeyboardInterrupt(), 130, "중단됨")])
def test_what_was_written_before_a_turn_broke_off_stays(cli, capsys, end, code, said):
    def step(kw):
        kw["on_token"]("이미 읽고 있던 설명")
        raise end

    assert cli(["run", "해줘"], [step], screen=True) == code
    out = capsys.readouterr().out
    assert out.count("이미 읽고 있던 설명") == 1 and out.index("이미 읽고") < out.index(said)


def test_a_character_the_encoding_of_the_output_lacks_takes_nothing_else_along(tmp_path):
    import subprocess
    script = f"""if 1:
        import koda.cli as C
        async def run_task(task, ws, approver, on_token, on_phase, **kw):
            on_token("다 됐습니다 🎉 확인하세요")
            return dict(final="다 됐습니다 🎉 확인하세요", verdict="pass", empty_final=False, tool_calls=1)
        C.run_task, C._preflight_config, C._review = run_task, lambda **k: None, lambda *a: None
        raise SystemExit(C.main(["run", "해줘", "--yolo", "--no-mcp", "--workspace", {str(tmp_path)!r}]))"""
    ended = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=30, env={**os.environ, "PYTHONIOENCODING": "euc-kr"})
    assert ended.returncode == 0 and ended.stdout.decode("euc-kr").startswith("다 됐습니다 ? 확인하세요\n")


@pytest.mark.parametrize("argv, stdin", [(["run", "서버 띄워줘", "--yolo"], ""), (["chat", "--yolo"], "서버 띄워줘\n")])
def test_the_user_hears_that_a_server_ends_with_koda(cli, tmp_path, capsys, argv, stdin):
    from koda import proc
    from koda.tools import make_shell_tools
    from koda.workspace import Workspace
    told = []

    async def start(kw):
        tool = next(t for t in make_shell_tools(Workspace(tmp_path), kw["session"].jobs) if t.name == "run_command")
        told.append(await tool.ainvoke({"command": "sleep 41.17", "background": True}))
        told.append(await tool.ainvoke({"command": "sleep 41.18 & echo up"}))
        told.append(await tool.ainvoke({"command": "sleep 41.19", "timeout": 1}))        # slow, or a server nobody said is one
        await tool.ainvoke({"command": "true"})

    def step(kw):
        import asyncio
        import threading
        worker = threading.Thread(target=lambda: asyncio.run(start(kw)))       # the loop of the turn is running here
        worker.start()
        worker.join()
        return _result("켜 두었습니다")

    try:
        assert cli(argv, [step], stdin=stdin) == 0
        ended = {line for line in capsys.readouterr().err.splitlines() if "함께 껐습니다" in line}
        assert ended == {f"koda 와 함께 껐습니다: {c}" for c in ("sleep 41.17", "sleep 41.18 & echo up", "sleep 41.19")}
        assert ["Give them the command to start it themselves" in t for t in told[:2]] == [argv[0] == "run"] * 2 and "up" in told[1]
    finally:
        proc._reap()


@pytest.mark.parametrize("argv, task", [(["run", "--yolo", "--", "--verbose 옵션을 추가해줘"], "--verbose 옵션을 추가해줘"), (["run", "--", "고쳐줘"], "고쳐줘")])
def test_a_request_may_begin_with_a_dash(cli, argv, task):
    assert cli(argv, [_result("답")]) == 0 and cli.given[0][0] == task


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


def test_turn_that_ends_with_a_time_out_of_its_own_ends():
    import asyncio

    async def turn():
        await asyncio.sleep(0.01)
        raise TimeoutError("the server stopped in the middle of its reply")

    phases = []
    with pytest.raises(TimeoutError, match="stopped in the middle"):
        asyncio.run(C._run_with_heartbeat(turn(), phases.append, interval=0.05))
    assert len(phases) <= 1


def test_newest_session_goes_on(cli, tmp_path, capsys):
    assert cli(["chat"], [_result("하나를 했다")], stdin="하나\n") == 0
    first = Session.list_ids(tmp_path)[0]
    assert cli(["run", "둘", "--continue"], [_result("둘을 했다")]) == 0
    assert Session.list_ids(tmp_path) == [first] and cli.given[-1][1]["session"].id == first
    time.sleep(0.02)        # Linux would give both files the time of the same tick
    cut = Session(tmp_path, "cut")
    cut.transcript.user("긴 일을 해줘")
    assert cli(["run", "새 일"], [_result("했다")]) == 0
    assert '꺼진 세션이 있습니다: "긴 일을 해줘"' in capsys.readouterr().err
    assert cli(["run", "계속", "-c"], [_result("했다")]) == 0 and cli.given[-1][1]["session"].id not in ("cut", first)      # the newest is the one in between


def test_window_that_finds_the_session_taken_leaves_it_alone(tmp_path, monkeypatch, capsys):
    import koda.agent.run as G
    settings = ModelSettings(_env_file=None, primary="cloud", api_key="k", base_url="https://x/v1")
    monkeypatch.setattr(C, "load_model_settings", lambda: settings)
    monkeypatch.setattr(G, "load_model_settings", lambda: settings)
    monkeypatch.chdir(tmp_path)
    at_work = Session(tmp_path, "s")
    with at_work.working():
        at_work.transcript.user("긴 일을 해줘")
        before = at_work.transcript.path.read_bytes()
        assert C.main(["run", "나도 하나", "--resume", "s", "--no-mcp"]) == 2
    assert at_work.transcript.path.read_bytes() == before and "다른 koda 창에서 작업 중" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--workspace", "{app}", "--yolo", "run", "해줘"], ["run", "--workspace", "{app}", "--yolo", "해줘"], ["--yolo", "run", "해줘", "--workspace", "{app}"]])
def test_an_option_holds_wherever_it_stands(monkeypatch, tmp_path, argv):
    (tmp_path / "app").mkdir()
    given = []

    async def run_task(task, ws, approver, *a, **k):
        given.append((ws.root.name, getattr(approver, "auto", False)))
        return _result("답")

    monkeypatch.setattr(C, "run_task", run_task)
    monkeypatch.setattr(C, "_preflight_config", lambda **k: None)
    monkeypatch.setattr(C, "_review", lambda *a: None)
    assert C.main([a.format(app=tmp_path / "app") for a in argv]) == 0 and given == [("app", True)]


def test_a_refusal_stands_below_the_words_and_the_call_it_refuses(cli, capsys, monkeypatch):
    def step(kw):
        kw["on_token"]("파일을 만들겠습니다.")
        kw["on_phase"]("tool:run_command")
        assert kw["approver"]("run_command", {"command": "touch a"}) is False
        kw["on_token"]("만들지 못했습니다.")
        return _result("만들지 못했습니다.")

    monkeypatch.setattr(sys, "stderr", sys.stdout)          # as with 2>&1
    assert cli(["chat"], [step], stdin="만들어줘\n") == 0
    out = capsys.readouterr().out
    assert out.index("파일을 만들겠습니다.\n\n") < out.index("도구 실행: run_command") < out.index("[승인 거부]") < out.index("만들지 못했습니다.")


def test_a_run_that_fails_says_what_went_down_with_it(cli, tmp_path, capsys):
    from koda import proc

    def step(kw):
        kw["session"].jobs.start("sleep 41.27", ["sleep", "41.27"], tmp_path, {})
        raise RuntimeError("서버가 없다")

    try:
        assert cli(["run", "서버 켜줘"], [step]) == 2 and "koda 와 함께 껐습니다: sleep 41.27" in capsys.readouterr().err
    finally:
        proc._reap()


def test_a_folder_may_have_the_name_of_a_command(tmp_path, monkeypatch, home):
    (tmp_path / "run").mkdir()
    monkeypatch.chdir(tmp_path)
    assert C.main(["--workspace", "run", "mcp", "add", "ex", "--scope", "project", "--no-probe", "--", "npx", "pkg", "-y"]) == 0
    assert '"npx"' in next((tmp_path / "run" / "mcps").glob("*.json")).read_text()


def test_nothing_is_written_over_a_question(tmp_path):
    from types import SimpleNamespace

    from koda.notes import agent_event
    shown, asks = [], SimpleNamespace(asking=True)
    phases = C._Quiet(shown.append, asks)
    for p in ("tool:read_file", agent_event("asks", "k", "화면", what="npm test"), agent_event("breaks", "k", "화면", calls=3, seconds=12, why="서버 연결이 끊김")):          # a sub-agent works on beside the one that asks
        phases(p)
    assert not shown
    asks.asking = False
    phases("tool:edit_file")
    assert [C._format_phase(p) for p in shown] == ["· 도구 실행: read_file", "◆ 하위 에이전트 · 화면 · 멈춤 · 서버 연결이 끊김 · 도구 3번 · 12초", "· 도구 실행: edit_file"]        # that one asks can be seen by the question

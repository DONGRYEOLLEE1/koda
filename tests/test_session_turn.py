from __future__ import annotations

import asyncio
import os
import time
from contextlib import suppress
from pathlib import Path

import pytest
from harness import Run, calls, says
from langchain_core.messages import AIMessage, ToolMessage

from koda.checkpoint import Checkpoints
from koda.config import store_of
from koda.session import Session, SessionBusy
from koda.session_turn import SessionTurn, Undo
from koda.tools.undo import about_undo, make_undo_tool


def edit(old, new, path="a.py"):
    return ("edit_file", {"path": path, "old": old, "new": new})


def play(session, task, steps, **kw):
    """One turn of the session through the real graph, stored the way chat and the TUI store it."""
    turn = SessionTurn(session, task)
    run = Run(session.root, steps, task=task, transcript=session.transcript, log=turn.log, **kw)
    out = run()
    turn.finish({"task": run.agent.loop.turn.task, "final": out["answer"], "verdict": out["verdict"], "verify_detail": out["verify_detail"], "empty_final": not out["answer"].strip(), "tool_calls": len(turn.log.calls), "title": "제목"})
    return run


@pytest.fixture
def session(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    return Session(tmp_path)


def test_next_turn_sees_what_really_ran(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("고쳤고 테스트도 통과했다")])
    second = play(session, "확인해줘", [calls(("read_file", {"path": "a.py"})), says("2 다")])
    ran = [c["name"] for m in second.model.requests[0] for c in getattr(m, "tool_calls", [])]
    assert ran == ["edit_file"]                                     # the answer claimed a test run, the conversation shows none
    assert Session.load(session.root, session.id).turns[1]["record"] == "읽기·검색 1회"


def test_failed_verdict_is_told_to_the_next_turn(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("테스트도 통과했다")], verdicts=["fail"])
    second = play(session, "다음", [says("응")], work=False)
    assert "검증을 통과하지 못했다" in second.texts(0)[-1] and second.texts(0)[-1].endswith("다음")


def test_undo_goes_back_one_turn_at_a_time(session):
    a = session.root / "a.py"
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    play(session, "읽어줘", [calls(("read_file", {"path": "a.py"})), says("2")], work=False)
    play(session, "3 으로", [calls(edit("x = 2", "x = 3"), ("write_file", {"path": "b.py", "content": "y"})), says("했다")])
    loaded = Session.load(session.root, session.id)                 # survives a restart
    assert Undo(loaded).run() == (["a.py", "b.py"], []) and a.read_text() == "x = 2\n"
    assert "/undo 로 되돌린 파일: a.py, b.py" in loaded.transcript.view()[-1].text
    assert Undo(loaded).run() == (["a.py"], []) and a.read_text() == "x = 1\n"
    assert Undo(loaded).turn is None


def undoing(session, *calls_of_it, **kw):
    """A turn in which the user asks for it in words."""
    tools = {"own_tools": make_undo_tool(session), "about": {"undo": lambda args: about_undo(session, args)}}
    return play(session, "방금 거 되돌려줘", [*(calls(("undo", args)) for args in calls_of_it or [{}]), says("되돌렸다")], **tools, **kw)


def test_the_agent_takes_back_one_request_after_the_other(session):
    a = session.root / "a.py"
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    play(session, "3 으로", [calls(edit("x = 2", "x = 3"), ("write_file", {"path": "b.py", "content": "y"})), says("했다")])
    run = undoing(session)
    told = run.texts(1)[-1]
    assert a.read_text() == "x = 2\n" and not (session.root / "b.py").exists()
    assert '"3 으로"' in told and "a.py (이전 내용으로)" in told and "b.py (없앰)" in told and '그 앞의 요청 "2 로"' in told
    assert "-x = 3" in run.model.judged[0] and "이 턴 말고" not in run.model.judged[0]      # it is the turn's own doing
    session = Session.load(session.root, session.id)
    undoing(session)
    assert a.read_text() == "x = 1\n"
    assert "되돌릴 것이 없다" in undoing(session).texts(1)[-1]
    undoing(session, {"bring_back": True}, {"bring_back": True})
    assert a.read_text() == "x = 3\n" and (session.root / "b.py").exists()
    assert "다시 살릴 것이 없다" in undoing(session, {"bring_back": True}).texts(1)[-1]
    undoing(session, {}, {})
    assert a.read_text() == "x = 1\n" and not (session.root / "b.py").exists()


def test_what_is_done_in_the_same_breath_goes_back_with_the_undo(session):
    a = session.root / "a.py"
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    own = {"own_tools": make_undo_tool(session)}
    play(session, "그거 취소하고 7 로", [calls(("undo", {})), calls(edit("x = 1", "x = 7")), says("했다")], **own)
    undoing(session)
    assert a.read_text() == "x = 2\n" and Undo(session, "work").turn["task"] == "2 로"


def test_slash_undo_takes_back_what_the_agent_took_back(session):
    a = session.root / "a.py"
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    undoing(session)
    Undo(session).run()
    assert a.read_text() == "x = 2\n"
    Undo(session).run()
    assert a.read_text() == "x = 1\n" and Undo(session).turn is None


def test_slash_undo_of_bringing_back_leaves_the_work_taken_back(session):
    a = session.root / "a.py"
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    play(session, "3 으로", [calls(edit("x = 2", "x = 3")), says("했다")])
    undoing(session)
    undoing(session, {"bring_back": True})
    assert a.read_text() == "x = 3\n"
    Undo(session).run()
    assert a.read_text() == "x = 2\n"
    session = Session.load(session.root, session.id)
    assert Undo(session, "work").turn["task"] == "2 로" and Undo(session, "undo").turn is not None


def test_the_user_is_shown_what_an_undo_would_change(session):
    from koda.approvals import SessionApprover, preview
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    asked = []
    undoing(session, approver=SessionApprover(lambda name, args, offers, stop: asked.append((preview(name, args), offers)), session.root))
    assert asked == [("되돌릴 요청: 2 로\na.py (이전 내용으로)", [])] and (session.root / "a.py").read_text() == "x = 2\n"


def test_undo_says_what_it_did_when_the_session_cannot_be_saved(session, monkeypatch):
    a, save = session.root / "a.py", Session.save
    for old, new in ((1, 2), (2, 3), (3, 4)):
        play(session, f"{new} 로", [calls(edit(f"x = {old}", f"x = {new}")), says("했다")])
    monkeypatch.setattr(Session, "save", lambda self: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    assert Undo(session).run() == (["a.py"], []) and a.read_text() == "x = 3\n"
    Undo(session).skip()
    assert Undo(session).turn["task"] == "2 로"
    monkeypatch.setattr(Session, "save", save)
    session.save()
    assert Undo(Session.load(session.root, session.id)).turn["task"] == "2 로"          # what could not be written goes with the next save


def test_undo_leaves_later_edits_of_the_user_alone(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    (session.root / "a.py").write_text("x = 2  # mine\n")
    assert Undo(session).run() == ([], ["a.py"]) and "mine" in (session.root / "a.py").read_text()


def test_undo_does_not_touch_what_others_changed_while_the_turn_ran(session):
    # The user keeps typing in an editor, and another session works in the same folder.
    root = session.root
    (root / "notes.md").write_text("before\n")
    (root / "shared.py").write_text("s = 1\n")

    def meanwhile(messages):
        time.sleep(0.15)
        (root / "notes.md").write_text("my own notes\n")
        (root / "new_idea.md").write_text("mine\n")
        (root / "shared.py").write_text("s = 2  # edited by the agent, then by me\n")
        time.sleep(0.15)
        return says("했다")

    run = play(session, "2 로", [calls(edit("x = 1", "x = 2"), edit("s = 1", "s = 2", "shared.py"), ("run_command", {"command": "echo made > out.txt"})), meanwhile])
    judged = run.model.judged[0]
    assert "my own notes" not in judged and "+x = 2" in judged and "M shared.py (이 턴 말고 다른 곳에서도 고쳤다)" in judged        # nor is it held against the agent
    restored, kept = Undo(session).run()
    assert restored == ["a.py", "out.txt"] and kept == ["new_idea.md", "notes.md", "shared.py"]
    assert (root / "notes.md").read_text() == "my own notes\n" and (root / "new_idea.md").exists() and "then by me" in (root / "shared.py").read_text()


@pytest.mark.parametrize("reads", [True, False])
def test_what_changes_while_a_tool_of_a_server_only_reads_is_somebody_elses_work(session, reads):
    from langchain_core.tools import tool

    @tool
    def web_search(query: str) -> str:
        """Searches, while the user saves a file."""
        time.sleep(0.2)
        (session.root / "notes.md").write_text("typed meanwhile\n")
        time.sleep(0.2)
        return "found"

    web_search.metadata = {"readOnlyHint": reads}       # what the MCP adapter makes of a server's annotation
    run = play(session, "찾아서 고쳐줘", [calls(("web_search", {"query": "x"}), edit("x = 1", "x = 2")), says("했다")], extra_tools=[web_search])
    assert ("notes.md" in run.model.judged[0]) != reads
    assert Undo(session).run() == ((["a.py"], ["notes.md"]) if reads else (["a.py", "notes.md"], []))


def test_what_a_slow_command_writes_behind_its_call_is_the_turns_work(session):
    def wait(messages):
        time.sleep(0.3)
        return calls(("job", {"action": "wait", "id": 1}))

    run = play(session, "오래 걸리는 명령", [calls(("run_command", {"command": "sleep 1.3; echo made > late.txt", "timeout": 1})), wait, says("했다")])
    assert "A late.txt" in run.model.judged[0] and Undo(session).run() == (["late.txt"], [])


def test_what_a_command_in_the_background_has_written_is_the_turns_work_too(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    run = play(session, "만들어줘", [calls(("run_command", {"command": "sleep 0.5; echo made > gen.txt", "background": True})), calls(("job", {"action": "wait", "id": 1})), says("했다")])
    assert "A gen.txt" in run.model.judged[0] and Undo(session).run() == (["gen.txt"], [])       # and not the turn before


def test_a_job_of_an_earlier_turn_does_not_stand_in_the_way_of_undo(session):
    play(session, "2 로 바꾸고 앱도 띄워줘", [calls(edit("x = 1", "x = 2"), ("run_command", {"command": "sleep 0.8; exit 1", "background": True})), says("했다")], jobs=session.jobs)
    time.sleep(1)
    play(session, "x 가 뭐야?", [says("한도다")], work=False, jobs=session.jobs)       # hears of its end, and has changed nothing
    assert "sleep 0.8" in session.turns[-1]["record"] and Undo(session).run() == (["a.py"], [])


def test_undo_says_where_the_replaced_files_are(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2"), ("write_file", {"path": "b.py", "content": "y\n"})), says("했다")])
    undo = Undo(session)
    assert undo.run() == (["a.py", "b.py"], [])
    aside = Path(undo.aside)
    assert (aside / "a.py").read_text() == "x = 2\n" and (aside / "b.py").read_text() == "y\n"
    assert aside.parent == store_of(session.root) / "undone" and undo.aside in session.transcript.view()[-1].text


def test_undo_waits_for_the_koda_that_is_at_work_in_the_session(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    other = Session.load(session.root, session.id)
    undo = Undo(other)
    with session.working():
        before = session.transcript.path.read_bytes()
        with pytest.raises(SessionBusy):
            undo.run()
        assert session.transcript.path.read_bytes() == before
    play(session, "3 으로", [calls(edit("x = 2", "x = 3")), says("했다")])
    with pytest.raises(OSError, match="다른 창에서"):              # not the turn the user was shown
        undo.run()
    assert (session.root / "a.py").read_text() == "x = 3\n" and Undo(other).run() == (["a.py"], [])


@pytest.mark.parametrize("touch", [True, False])
def test_edit_that_something_touches_later_can_still_be_undone(session, touch):
    # A sync client sets attributes, or a formatter in watch mode writes the same content again.
    a = session.root / "a.py"
    play(session, "b.py 를 만들어줘", [calls(("write_file", {"path": "b.py", "content": "y\n"})), says("했다")])

    def meanwhile(messages):
        time.sleep(0.2)
        os.utime(a) if touch else a.write_text(a.read_text())
        time.sleep(0.2)
        return says("했다")

    run = play(session, "2 로", [calls(edit("x = 1", "x = 2")), meanwhile])
    assert "M a.py" in run.model.judged[0] and "+x = 2" in run.model.judged[0]
    assert Undo(session).run() == (["a.py"], []) and a.read_text() == "x = 1\n" and (session.root / "b.py").exists()


@pytest.mark.parametrize("call", [("create_dir", {"path": "src/components"}), ("run_command", {"command": "mkdir -p src/components"})])
def test_turn_that_only_makes_a_folder_is_a_turn_of_its_own(session, call):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    run = play(session, "폴더를 만들어줘", [calls(call), says("만들었다")])
    assert "A src/components/" in run.model.judged[0]            # with an empty list the verifier would send the agent back
    assert Undo(session).run() == (["src/components/"], []) and not (session.root / "src").exists() and (session.root / "a.py").read_text() == "x = 2\n"


def test_undo_stops_at_a_turn_whose_change_has_no_record(session):
    # Turn 2 deletes a file no snapshot holds. An undo that says nothing and takes back turn 1 instead would be the wrong one.
    (session.root / ".env.local").write_text("KEY=1\n")
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    turn = SessionTurn(session, ".env.local 을 지워줘")
    turn.log.checkpoint = Checkpoints(session.root).take()
    turn.log.on_tool_start({"name": "delete_path"}, "", run_id="1", inputs={"path": ".env.local"})
    (session.root / ".env.local").unlink()
    turn.log.on_tool_end("삭제함: .env.local", run_id="1")
    turn.finish({"final": "지웠다", "tool_calls": 1})
    assert Undo(session).plan() == Undo(session).run() == ([], [".env.local"]) and (session.root / "a.py").read_text() == "x = 2\n"
    Undo(session).skip()
    assert Undo(session).run() == (["a.py"], [])


@pytest.mark.parametrize("entry", [["a" * 40, "b" * 40], {"before": "a" * 40, "after": "b" * 40, "paths": ["a.py"], "unrecorded": []}, {"record": "a" * 40}])
def test_turn_stored_by_an_older_koda_or_no_longer_in_the_store_cannot_be_undone(session, entry):
    session.add_turn("2 로", "했다", "pass", undo=entry)
    session.save()
    undo = Undo(Session.load(session.root, session.id))
    for ask in (undo.plan, undo.run):
        with pytest.raises(OSError, match="기록이"):
            ask()
    undo.skip()
    assert Undo(session).turn is session.turns[0] and Undo(Session.load(session.root, session.id)).turn is None


def test_names_that_are_not_utf8_do_not_stop_a_session(session):
    name = "한글.txt".encode("cp949").decode("utf-8", "surrogateescape")
    store = Checkpoints(session.root)
    store.take()
    session.add_turn("압축을 풀어줘", "풀었다", "pass", undo={"record": store._store({"files": [], "modes": {}, "along": {}, "left": [name]})})
    session.save()
    _, left = Undo(Session.load(session.root, session.id)).plan()
    assert len(left) == 1 and left[0].endswith(".txt") and left[0].encode()


def test_stopped_turn_keeps_its_record_and_can_be_undone(session):
    turn = SessionTurn(session, "2 로")
    run = Run(session.root, [calls(edit("x = 1", "x = 2")), calls(("run_command", {"command": "sleep 30"})), says("끝")], log=turn.log)

    async def main():
        task = asyncio.create_task(run.go())
        while not turn.log.calls:
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(main(), 20))
    assert "수정한 파일: a.py" in turn.interrupted("사용자가 중단함")
    assert "중단함" in session.history[-1]["content"] and "a.py" in session.transcript.view()[-1].text
    assert Undo(session).run() == (["a.py"], []) and (session.root / "a.py").read_text() == "x = 1\n"


def test_answer_is_kept_when_only_its_check_was_stopped(session):
    turn = SessionTurn(session, "2 로")
    run = Run(session.root, [calls(edit("x = 1", "x = 2")), says("고쳤다")], transcript=session.transcript, log=turn.log)

    async def main():
        started = asyncio.Event()

        async def for_ever(stop):
            started.set()
            await asyncio.sleep(30)

        run.agent._verified = for_ever
        task = asyncio.create_task(run.go())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(main(), 20))
    assert turn.interrupted("사용자가 중단함")
    assert (session.turns[-1]["answer"], session.turns[-1]["verdict"]) == ("고쳤다", "unverified")
    assert play(session, "다음", [says("응")], work=False).texts(0)[-1].startswith("(koda: 바로 앞 답은 나왔지만 확인하는 도중에")
    assert Undo(session).run() == (["a.py"], [])


def test_stopping_the_repair_of_an_answer_keeps_the_answer(session):
    turn, reached = SessionTurn(session, "2 로"), []

    def slow(messages):
        reached.append(1)
        time.sleep(3)
        return says("고쳤다")

    run = Run(session.root, [calls(edit("x = 1", "x = 2")), says("2 로 바꿨다"), slow], transcript=session.transcript, log=turn.log, verdicts=["fail"])

    async def main():
        task = asyncio.create_task(run.go())
        while not reached:
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(main(), 20))
    assert turn.interrupted("사용자가 중단함")
    assert (session.turns[-1]["answer"], session.turns[-1]["verdict"]) == ("2 로 바꿨다", "fail")
    assert "검증에서 걸렸고" in play(session, "다음", [says("응")], work=False).texts(0)[-1]


def test_stopping_the_repair_keeps_the_answers_to_all_that_was_asked(session):
    t, turn = session.transcript, SessionTurn(session, "2 로 바꾸고 이유도 알려줘")
    t.user("2 로 바꾸고 이유도 알려줘")
    t.ai(AIMessage("바꿨다. 이유는 이렇다"))
    t.user("배포는?")
    t.ai(AIMessage("make release"))
    t.note("verify", "테스트를 돌리지 않았다")         # the verifier has read both
    assert turn.interrupted("사용자가 중단함")
    assert (session.turns[-1]["answer"], session.turns[-1]["verdict"]) == ("바꿨다. 이유는 이렇다\n\nmake release", "fail")


@pytest.mark.parametrize("then", ["go on", "undo", "restart"])
def test_turn_that_could_not_be_saved_at_once_stays_one_turn(session, monkeypatch, then):
    save = Session.save
    monkeypatch.setattr(Session, "save", lambda self: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    with pytest.raises(OSError):
        play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")], verdicts=["fail"])
    monkeypatch.setattr(Session, "save", save)
    if then == "restart":           # koda saves once more when it is closed
        session.save()
        assert Session.unfinished(session.root) == ""
        session = Session.load(session.root, session.id)
    if then != "undo":
        with session.working():
            run = play(session, "다음", [says("응")], work=False)
        assert "검증을 통과하지 못했다" in run.texts(0)[-1] and "koda 가 꺼졌다" not in run.texts(0)[-1]
    assert [t["task"] for t in session.turns] == ["2 로", "다음"][:1 + (then != "undo")]
    assert Undo(session).run() == (["a.py"], []) and (session.root / "a.py").read_text() == "x = 1\n"


def test_words_sent_during_the_work_are_part_of_the_stored_turn(session):
    waiting = ["주석도 달아줘"]
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")], inbox=lambda: [waiting.pop()] if waiting and session.transcript.last("tool") else [])
    assert session.turns[-1]["task"].startswith("2 로") and session.turns[-1]["task"].endswith("주석도 달아줘")
    session.transcript.user("셋째")
    session.transcript.user("덧붙임")
    cut_off = Session.load(session.root, session.id)            # koda was killed in the next one
    assert cut_off.turns[-1]["task"].startswith("셋째") and cut_off.turns[-1]["task"].endswith("덧붙임")


def test_first_answer_is_kept_when_what_was_added_breaks_off(session):
    t, turn = session.transcript, SessionTurn(session, "a.py 가 뭐야?")
    t.user("a.py 가 뭐야?")
    t.ai(AIMessage("설정이다"))
    t.user("README 도 고쳐줘")
    assert turn.interrupted("오류로 끝남")
    stored = Session.load(session.root, session.id).turns[-1]
    assert stored["answer"].startswith("설정이다") and "덧붙인 요청의 답은 없다" in stored["answer"] and stored["task"].endswith("README 도 고쳐줘")


def test_first_answer_is_kept_when_the_work_on_the_second_is_stopped(session):
    def stopped(kind, **more):
        t, turn = session.transcript, SessionTurn(session, "a.py 가 뭐야?")
        for asked, said in (("a.py 가 뭐야?", "설정이다"), ("테스트도 돌려줘", "돌려 두었다")):
            t.user(asked)
            t.ai(AIMessage(said))
        t.note(kind, "결과나 의견", **more)
        assert turn.interrupted("사용자가 중단함")
        return session.turns[-1]["answer"], session.turns[-1]["verdict"]

    assert stopped("job", stands=True) == ("설정이다\n\n(사용자가 중단함. 덧붙인 요청의 답은 없다.)", None)
    assert stopped("verify") == ("설정이다\n\n돌려 두었다", "fail")          # the objection is to both, and both stand on the screen


def test_name_given_during_a_turn_stays(session):
    turn = SessionTurn(session, "2 로")
    session.title, session.title_manual = "결제 버그", True         # /rename, while the agent answers
    turn.finish({"final": "답", "title": "모델이 지은 제목"})
    assert session.title == "결제 버그"


def test_undo_stops_at_a_turn_without_a_way_back(session, monkeypatch):
    # Going on to the turn before it would put old contents over edits that are still there.
    a = session.root / "a.py"
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    monkeypatch.setattr("koda.checkpoint.Checkpoints._take", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    play(session, "3 으로", [calls(edit("x = 2", "x = 3")), says("했다")])
    monkeypatch.undo()
    session = Session.load(session.root, session.id)
    for ask in (Undo(session).plan, Undo(session).run):
        with pytest.raises(OSError):
            ask()
    assert a.read_text() == "x = 3\n" and not session.turns[-1].get("undone")
    Undo(session).skip()
    older = Undo(Session.load(session.root, session.id))            # stays skipped after a restart
    assert older.turn["task"] == "2 로"
    assert older.run() == ([], ["a.py"]) and a.read_text() == "x = 3\n"       # changed since, by the turn that was skipped


@pytest.mark.parametrize("reopened", [False, True])
def test_a_turn_that_could_not_be_saved_at_once_is_there_once(session, monkeypatch, reopened):
    save = Session.save
    monkeypatch.setattr(Session, "save", lambda self: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    with pytest.raises(OSError):
        play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    monkeypatch.setattr(Session, "save", save)
    if reopened:
        session.save()          # as koda does once more when it is closed
        session = Session.load(session.root, session.id)
    with session.working():
        run = play(session, "다음", [says("응")], work=False)
    assert "koda 가 꺼졌다" not in run.texts(0)[-1]
    again = Session.load(session.root, session.id)
    assert [(t["task"], t["answer"]) for t in again.turns] == [("2 로", "했다"), ("다음", "응")] and Undo(again).run() == (["a.py"], [])
    again.transcript.path.unlink()                                  # somebody has cleaned up: a turn that is cut off now has the number of an older one
    again = Session.load(session.root, session.id)
    again.transcript.user("셋째")
    assert [t["task"] for t in Session.load(session.root, session.id).turns] == ["2 로", "다음", "셋째"]


@pytest.mark.parametrize("fails", ["the answer", "a result"])
@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("then", ["go on", "undo", "restart"])
def test_turn_whose_end_the_log_could_not_take_is_kept(session, monkeypatch, fails, saved, then):
    (session.root / "b.py").write_text("y = 1\n")
    play(session, "y 를 2 로", [calls(edit("y = 1", "y = 2", "b.py")), says("했다")])

    def full(self, *entries):
        if entries or not saved:
            raise OSError(28, "No space left on device")

    def fill(reply):
        monkeypatch.setattr(type(session.transcript), "keep", full)
        if not saved:
            monkeypatch.setattr(Session, "save", full)
        return reply

    turn, steps = SessionTurn(session, "2 로"), [calls(edit("x = 1", "x = 2")), says("했다")]
    if fails == "the answer":
        steps[1] = lambda messages: fill(says("했다"))
    else:
        turn.log.on_tool_end = lambda output, end=turn.log.on_tool_end, **kw: fill(end(output, **kw))
    with session.working():
        with pytest.raises(OSError):
            Run(session.root, steps, task="2 로", transcript=session.transcript, log=turn.log)()
        with suppress(OSError):
            turn.interrupted("오류로 끝남: OSError")
    monkeypatch.undo()
    if then == "restart":
        session.save()              # as koda does once more when it is closed
        assert Session.unfinished(session.root) == ""
        session = Session.load(session.root, session.id)
    if then == "go on":
        with session.working():
            sent = play(session, "다음", [says("응")], work=False).texts(0)       # the harness checks that every call has its result
        assert "앞 요청을 하는 도중에" in sent[-1] and sent[-1].endswith("다음")
    assert [t["task"] for t in session.turns] == ["y 를 2 로", "2 로", "다음"][:2 + (then == "go on")] and "답은 없다" in session.turns[1]["answer"]
    assert Undo(session).run() == (["a.py"], []) and (session.root / "a.py").read_text() == "x = 1\n" and (session.root / "b.py").read_text() == "y = 2\n"


@pytest.mark.parametrize("came", ["nothing", "an answer", "an objection"])
def test_a_stopped_turn_that_could_not_be_stored_is_there_after_a_restart(session, monkeypatch, came):
    # A disk without room for the session file can still take a line of the log, and `koda run` saves only once.
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    log, turn, reply = session.transcript, SessionTurn(session, "3 으로"), calls(edit("x = 2", "x = 3"))
    log.user("3 으로")
    log.ai(reply)
    log.tool(ToolMessage("수정함: a.py", tool_call_id=reply.tool_calls[0]["id"], name="edit_file"))
    turn.log.calls.append(("edit_file", "a.py", True, "수정함"))
    if came != "nothing":
        log.ai(AIMessage("했다"))
    if came == "an objection":
        log.note("verify", "테스트를 돌리지 않았다")
    with monkeypatch.context() as full, pytest.raises(OSError):
        full.setattr(Session, "save", lambda self: (_ for _ in ()).throw(OSError(28, "No space left on device")))
        turn.interrupted("사용자가 중단함")
    again = Session.load(session.root, session.id)
    assert [t["task"] for t in again.turns] == ["2 로", "3 으로"] and Undo(again).turn["task"] == "3 으로"         # /undo would take back the turn before


def test_turn_that_is_stored_without_a_step_in_the_log_is_not_taken_for_an_answered_one(session):
    play(session, "하나", [says("답")], work=False)
    turn = SessionTurn(session, "둘")
    session.transcript.user("둘")
    turn.log.calls.append(("run_command", "make", True, "exit_code=0"))         # it ran in the background and ended before this request
    session.transcript.keep = lambda *entries: (_ for _ in ()).throw(OSError(28, "No space left on device")) if entries else None
    turn.interrupted("오류로 끝남: OSError")
    del session.transcript.keep
    with session.working():
        assert "앞 요청을 하는 도중에" in session.transcript.view()[-1].text and [t["task"] for t in session.turns] == ["하나", "둘"]


def test_a_refuted_answer_whose_note_the_log_could_not_take_is_kept(session, monkeypatch):
    note = type(session.transcript).note
    monkeypatch.setattr(type(session.transcript), "note", lambda self, kind, text, **kw: note(self, kind, text, **kw) if kind != "doubt" else (_ for _ in ()).throw(OSError(28, "No space left on device")))
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")], verdicts=["fail"])
    assert [(t["answer"], t["verdict"]) for t in Session.load(session.root, session.id).turns] == [("했다", "fail")] and Undo(session).run() == (["a.py"], [])


@pytest.mark.parametrize("sent_on_by", ["verifier", "job"])
def test_a_result_the_log_could_not_take_does_not_end_the_session(session, monkeypatch, sent_on_by):
    # koda falls back on the answer from before, so the turn ends well, and no server takes a call without its result.
    tool = type(session.transcript).tool
    monkeypatch.setattr(type(session.transcript), "tool", lambda self, m: tool(self, m) if "loud" not in m.content else (_ for _ in ()).throw(OSError(28, "No space left on device")))
    first = [edit("x = 1", "x = 2"), *([("run_command", {"command": "sleep 1.3", "timeout": 1})] if sent_on_by == "job" else [])]
    play(session, "2 로", [calls(*first), says("했다"), calls(("run_command", {"command": "echo loud"})), says("끝")], verdicts=["fail"] if sent_on_by == "verifier" else ["pass"])
    assert [(t["answer"], t["verdict"]) for t in session.turns] == [("했다", "fail" if sent_on_by == "verifier" else "unverified")] and session.transcript.unfinished < 0
    play(session, "다음", [says("응")], work=False)            # the harness checks that every call has its result


def test_turn_that_did_nothing_is_not_kept(session):
    turn = SessionTurn(session, "질문")
    assert turn.interrupted("오류로 끝남") == "" and not session.transcript.entries       # the agent never had it, and a note would speak of the request before
    session.transcript.user("질문")
    assert turn.interrupted("사용자가 중단함") == "" and "실행된 것은 없다" in session.transcript.view()[-1].text
    assert not turn.finish({"final": "", "empty_final": True, "tool_calls": 0})
    assert session.history == [] and session.turns == [] and Undo(session).turn is None


def test_read_turn_has_nothing_to_undo(session):
    play(session, "읽어줘", [calls(("read_file", {"path": "a.py"})), says("1")], work=False)
    assert session.turns[0]["undo"] is None

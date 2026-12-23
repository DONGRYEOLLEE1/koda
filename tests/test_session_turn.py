from __future__ import annotations

import asyncio
import time

import pytest
from harness import Run, calls, says

import koda.session_turn as T
from koda.memory import Memory
from koda.session import Session
from koda.session_turn import SessionTurn, Undo


def edit(old, new, path="a.py"):
    return ("edit_file", {"path": path, "old": old, "new": new})


def play(session, task, steps, **kw):
    """One turn of the session through the real graph, stored the way chat and the TUI store it."""
    turn = SessionTurn(session, task)
    given = turn.inputs()
    run = Run(session.root, steps, task=task, history=given["history"], record=given["record"], log=turn.log, **kw)
    out = run()
    turn.finish({"final": out["answer"], "route": out["route"], "verdict": out.get("verdict"), "empty_final": not out["answer"].strip(), "tool_calls": len(turn.log.calls), "title": "제목"})
    return run


@pytest.fixture
def session(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    return Session(tmp_path)


def test_next_turn_is_told_what_really_ran(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("고쳤고 테스트도 통과했다")])
    second = play(session, "확인해줘", [calls(("read_file", {"path": "a.py"})), says("2 다")])
    request = second.texts(0)[-1]
    assert "수정한 파일: a.py" in request and "실행한 명령" not in request         # the answer claimed a test run, the record does not
    assert Session.load(session.root, session.id).record == session.record == "읽기·검색 1회"


def test_undo_goes_back_one_turn_at_a_time(session):
    a = session.root / "a.py"
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    play(session, "읽어줘", [calls(("read_file", {"path": "a.py"})), says("2")], route="read")
    play(session, "3 으로", [calls(edit("x = 2", "x = 3"), ("write_file", {"path": "b.py", "content": "y"})), says("했다")])
    loaded = Session.load(session.root, session.id)                 # survives a restart
    assert Undo(loaded).run() == (["a.py", "b.py"], []) and a.read_text() == "x = 2\n"
    assert "/undo 로 되돌린 파일: a.py, b.py" in loaded.record
    assert Undo(loaded).run() == (["a.py"], []) and a.read_text() == "x = 1\n"
    assert Undo(loaded).turn is None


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
    assert "my own notes" not in run.model.judged[0] and "+x = 2" in run.model.judged[0]        # nor is it held against the agent
    restored, kept = Undo(session).run()
    assert restored == ["a.py", "out.txt"] and kept == ["new_idea.md", "notes.md", "shared.py"]
    assert (root / "notes.md").read_text() == "my own notes\n" and (root / "new_idea.md").exists() and "then by me" in (root / "shared.py").read_text()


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
    assert "중단함" in session.history[-1]["content"] and "a.py" in session.record
    assert Undo(session).run() == (["a.py"], []) and (session.root / "a.py").read_text() == "x = 1\n"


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


def test_turn_that_did_nothing_leaves_no_trace(session):
    turn = SessionTurn(session, "질문")
    assert turn.interrupted("사용자가 중단함") == ""
    assert not turn.finish({"final": "", "empty_final": True, "route": "read", "tool_calls": 0})
    assert session.history == [] and session.turns == [] and Undo(session).turn is None


def test_read_turn_has_nothing_to_undo(session):
    play(session, "읽어줘", [calls(("read_file", {"path": "a.py"})), says("1")], route="read")
    assert session.turns[0]["undo"] is None


def test_unconfirmed_work_is_marked_for_the_next_turn(session):
    session.add_turn("a", "했다", "edit", "unverified")
    assert session.history[-1]["content"].endswith("(koda 검증: 확인하지 못함)")


def test_failure_after_the_answer_is_only_mentioned(session, monkeypatch):
    async def broken(*a, **k):
        raise RuntimeError("model gone")

    monkeypatch.setattr(T, "remember_from_turn", broken)
    monkeypatch.setattr(T, "summarize_history", broken)
    for i in range(6):
        session.add_turn(f"q{i}", "답" * 100, "read", None)
    said = []
    asyncio.run(SessionTurn(session, "q").afterwards(Memory(session.root), {"final": "답"}, None, 1, lambda *a: None, said.append))
    assert len(said) >= 1 and all("RuntimeError" in s or "압축 중" in s for s in said) and len(session.history) == 12

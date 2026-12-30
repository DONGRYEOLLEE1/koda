"""The agent's own list of what there is to do. The user sees it, it outlives a cut, and nobody holds the agent to it."""
from __future__ import annotations

from harness import Run, calls, says

from koda.tools.todo import last_list

EDIT = ("edit_file", {"path": "a.py", "old": "x = 1", "new": "x = 2"})


def todo(*states):
    return ("todo_write", {"todos": [{"content": f"일 {i}", "status": s} for i, s in enumerate(states, 1)]})


def files(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    return tmp_path


def test_it_is_on_the_screen_and_an_answer_stands_whatever_is_open_on_it(tmp_path):
    run = Run(files(tmp_path), [calls(todo("in_progress", "pending")), calls(EDIT, todo("completed", "in_progress")), says("첫째를 끝냈습니다.")])
    r = run()
    assert r["answer"] == "첫째를 끝냈습니다." and r["verdict"] == "pass" and not run.agent.loop.turn.objections
    assert [p for p in run.phases if p.startswith("todo:")] == ["todo:0/2:일 1", "todo:1/2:일 2"]


def test_a_list_that_was_refused_changes_nothing(tmp_path):
    run = Run(files(tmp_path), [calls(todo("completed")), calls(("todo_write", {"todos": [{"content": "일", "status": "done"}]})), says("끝")])
    run()
    assert last_list(run.transcript.entries) == [{"content": "일 1", "status": "completed"}] and "The arguments do not fit" in run.texts(2)[-1]


def test_it_stands_in_the_record_of_its_own_request(tmp_path):
    first = Run(files(tmp_path), [calls(todo("completed", "in_progress")), says("잠깐만요?")])
    first()
    assert "- [x] 일 1\n- [ ] 일 2" in first.agent.loop.facts()
    first.transcript.note("stopped", "It has stopped")
    later = Run(tmp_path, [says("안녕하세요")], task="안녕", transcript=first.transcript)
    later()
    assert "일 2" not in later.agent.loop.facts()       # the user has dropped that request

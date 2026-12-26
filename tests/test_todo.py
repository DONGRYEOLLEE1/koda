"""The agent's own list of what there is to do: it has to be done before the answer stands, and it outlives a cut."""
from __future__ import annotations

from harness import Run, calls, says

from koda.tools.todo import last_list

EDIT = ("edit_file", {"path": "a.py", "old": "x = 1", "new": "x = 2"})


def todo(*states):
    return ("todo_write", {"todos": [{"content": f"일 {i}", "status": s} for i, s in enumerate(states, 1)]})


def files(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    return tmp_path


def test_an_answer_with_open_items_is_sent_back(tmp_path):
    run = Run(files(tmp_path), [calls(todo("in_progress", "pending")), calls(EDIT, todo("completed", "in_progress")), says("첫째를 끝냈습니다."), calls(todo("completed", "completed")), says("둘 다 끝냈습니다.")])
    r = run()
    assert r["answer"] == "둘 다 끝냈습니다." and r["verdict"] == "pass" and run.notes(3) == ["todo"]
    assert "- [ ] 일 2" in run.texts(3)[-1] and "일 1" not in run.texts(3)[-1]
    assert [p for p in run.phases if p.startswith(("todo:", "retry:"))] == ["todo:0/2 · 지금: 일 1", "todo:1/2 · 지금: 일 2", "retry:할 일 남음", "todo:2/2"]


def test_it_does_not_insist_for_ever(tmp_path):
    run = Run(files(tmp_path), [calls(EDIT, todo("completed", "pending")), says("여기까지 했습니다.")])
    assert run()["answer"] == "여기까지 했습니다." and run.agent.loop.turn.objections.count("todo") == 2


def test_a_question_may_come_before_the_end(tmp_path):
    run = Run(files(tmp_path), [calls(EDIT, todo("completed", "pending")), says("둘째는 어느 쪽으로 할까요?")])
    assert run()["answer"].endswith("할까요?") and "todo" not in run.agent.loop.turn.objections


def test_a_list_of_an_earlier_request_binds_nobody(tmp_path):
    first = Run(files(tmp_path), [calls(EDIT, todo("completed", "pending")), says("어느 쪽으로 할까요?")])
    first()
    later = Run(tmp_path, [says("안녕하세요")], work=False, task="안녕", transcript=first.transcript)
    assert later()["answer"] == "안녕하세요" and not later.agent.loop.turn.objections


def test_a_list_that_was_refused_changes_nothing(tmp_path):
    run = Run(files(tmp_path), [calls(todo("completed")), calls(("todo_write", {"todos": [{"content": "일", "status": "done"}]})), says("끝")], work=False)
    run()
    assert last_list(run.transcript.entries) == [{"content": "일 1", "status": "completed"}] and "인자가 맞지 않아" in run.texts(2)[-1]


def test_it_stands_in_the_record_after_a_cut(tmp_path):
    run = Run(files(tmp_path), [calls(todo("completed", "in_progress")), says("잠깐만요?")], work=False)
    run()
    assert "네가 적은 할 일 목록)\n- [x] 일 1\n- [ ] 일 2" in run.agent.loop.facts()

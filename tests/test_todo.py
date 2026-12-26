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


def test_a_question_need_not_end_with_its_mark(tmp_path):
    for asks in ("둘째는 어느 쪽으로 할까요?\n\n- 가: 빠르다\n- 나: 안전하다", "**둘째는 어느 쪽으로 할까요?**", "둘째에 쓸 이름을 알려 주세요."):
        run = Run(files(tmp_path), [calls(EDIT, todo("completed", "pending")), says(asks)])
        assert run()["answer"] == asks and not run.agent.loop.turn.objections


def test_enough_is_enough(tmp_path):
    said = ["그만하고 여기까지 한 것만 알려줘"]
    run = Run(files(tmp_path), [calls(EDIT, todo("completed", "pending")), says("첫째까지 했습니다.")], inbox=lambda: [said.pop()] if said else [])
    assert run()["answer"] == "첫째까지 했습니다." and not run.agent.loop.turn.objections


def test_a_list_that_went_wrong_leaves_the_one_before(tmp_path):
    run = Run(files(tmp_path), [calls(EDIT, todo("completed", "pending")), calls(("todo_write", {})), says("다 했습니다."), says("다 했습니다.")])
    run()
    assert run.agent.loop.turn.objections.count("todo") == 2         # the second item is still open


def test_a_ticked_list_is_no_work(tmp_path):
    run = Run(files(tmp_path), [calls(todo("completed")), says("고쳤습니다."), calls(EDIT), says("이제 고쳤습니다.")])
    assert run()["answer"] == "이제 고쳤습니다." and "no_work" in run.notes(2)


def test_a_request_that_goes_on_keeps_the_list_of_the_one_that_was_stopped(tmp_path):
    first = Run(files(tmp_path), [calls(EDIT, todo("completed", "pending")), RuntimeError("away")])
    try:
        first()
    except RuntimeError:
        pass
    first.transcript.note("stopped", "멈췄다")
    later = Run(tmp_path, [says("다 했습니다."), calls(todo("completed", "completed")), says("둘 다 끝냈습니다.")], task="계속해", transcript=first.transcript, work=False)
    assert later()["answer"] == "둘 다 끝냈습니다." and "todo" in later.agent.loop.turn.objections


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

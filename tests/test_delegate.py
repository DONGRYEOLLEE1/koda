"""Sub-agents that are given a piece of the work: a conversation of their own, the same rules, and only the report comes back."""
from __future__ import annotations

import threading
import time

import pytest
from harness import Run, calls, says


@pytest.fixture
def ws(tmp_path):
    for name in "ab":
        (tmp_path / f"{name}.py").write_text("x = 1\n")
    return tmp_path


def give(*names):
    return calls(*(("delegate", {"title": f"{n} 고치기", "task": f"{n}.py 의 x 를 2 로 바꾼다"}) for n in names))


def edit(name, new="x = 2"):
    return calls(("edit_file", {"path": f"{name}.py", "old": "x = 1", "new": new}))


def piece(messages) -> str:
    """Which piece the sub-agent asked has, "" for the agent itself."""
    first = messages[1].text
    return first.split("[맡은 일: ")[1][0] if "[맡은 일: " in first else ""


def test_a_piece_of_work_is_done_and_only_its_report_comes_back(ws):
    run = Run(ws, [give("a"), edit("a"), says("a.py 를 고쳤고 확인했다"), says("다 고쳤다")], task="a.py 와 b.py 의 x 를 2 로. 이름은 그대로")
    r = run()
    assert r["answer"] == "다 고쳤다" and r["verdict"] == "pass" and (ws / "a.py").read_text() == "x = 2\n"
    of_it, main = run.model.requests[1], run.model.requests[3]
    assert "이름은 그대로" in of_it[1].text and "a.py 의 x 를 2 로 바꾼다" in of_it[1].text and "하위 에이전트다" in of_it[0].text
    assert main[-1].text == "a.py 를 고쳤고 확인했다" and not any("수정함" in m.text for m in main)
    assert "M a.py" in run.model.judged[0] and "edit_file" in run.model.judged[0]            # the verifier sees what it did
    assert "delegate" in run.agent.loop.calls.tools and [p for p in run.phases if p.startswith("agent:")] == ["agent:하위 에이전트 · a 고치기 · 시작", "agent:하위 에이전트 · a 고치기 · 끝남 · 도구 1번 · 0초"]


def test_a_sub_agent_cannot_set_others_to_work(ws):
    run = Run(ws, [give("a"), give("b"), says("혼자 했다"), says("끝")])
    run()
    assert "'delegate' 도구는 없다" in run.model.requests[2][-1].text


def test_several_work_at_once_where_the_server_allows_it(ws):
    both, before = threading.Barrier(2, timeout=10), []

    def model(messages):
        name, last = piece(messages), messages[-1]
        if not name:
            return says("둘 다 고쳤다") if last.type == "tool" else give("a", "b")
        if last.type != "tool":
            both.wait()         # each waits until the other is at work as well
            return edit(name)
        before.append(run.log.checkpoint)
        return says(f"{name} 끝")

    run = Run(ws, [model])
    run.agent.loop.calls.at_once = frozenset({"delegate"})
    assert run()["verdict"] == "pass" and (ws / "a.py").read_text() == (ws / "b.py").read_text() == "x = 2\n"
    assert before[0] == before[1] and run.agent.checkpoints.held(before[0], "a.py") == run.agent.checkpoints.held(before[0], "b.py") == b"x = 1\n"       # one picture from before both
    assert [m.text for m in run.model.requests[-1] if m.type == "tool"] == ["a 끝", "b 끝"]


def test_one_after_the_other_on_a_server_at_home(ws):
    order = []

    def model(messages):
        name, last = piece(messages), messages[-1]
        if not name:
            return says("끝") if last.type == "tool" else give("a", "b")
        order.append(name)
        return says(f"{name} 끝") if last.type == "tool" else edit(name)

    Run(ws, [model])()
    assert order == ["a", "a", "b", "b"]


def test_their_questions_do_not_come_at_once(ws):
    asking, most, asked = [], [], []

    def approver(name, args):
        asking.append(name)
        most.append(len(asking))
        asked.append((name, args.get("path")))
        time.sleep(0.05)
        asking.remove(name)
        return args.get("path") != "b.py"

    def model(messages):
        name, last = piece(messages), messages[-1]
        if not name:
            return says("끝") if last.type == "tool" else give("a", "b")
        return says(last.text[:30]) if last.type == "tool" else edit(name)

    run = Run(ws, [model], approver)
    run.agent.loop.calls.at_once = frozenset({"delegate"})
    run()
    assert max(most) == 1 and sorted(asked) == [("edit_file", "a.py"), ("edit_file", "b.py")]        # nobody is asked about delegate itself
    assert (ws / "a.py").read_text() == "x = 2\n" and (ws / "b.py").read_text() == "x = 1\n"


def test_no_more_than_so_many(ws, monkeypatch):
    import koda.agent.run as R
    monkeypatch.setattr(R, "DELEGATES", 1)
    run = Run(ws, [give("a", "b"), edit("a"), says("a 끝"), says("끝")])
    run()
    assert "맡길 수 있는 횟수를 다 썼다" in run.model.requests[-1][-1].text


def test_the_screen_can_tell_whose_call_it_is(ws):
    from koda.notes import agent_key
    from koda.tui.tool_handler import ToolActivityHandler
    seen = []
    run = Run(ws, [give("a"), edit("a"), says("끝"), says("다 했다")], callbacks=[ToolActivityHandler(seen.append)])
    run()
    key = agent_key("a.py 의 x 를 2 로 바꾼다")
    starts = [(m.name, m.title, m.agent, m.starts) for m in seen if type(m).__name__ == "ToolStart"]
    assert starts == [("delegate", "a 고치기", "", key), ("edit_file", "수정 · a.py", key, "")]
    assert [type(m).__name__ for m in seen].count("ReplyStart") == 2           # of the agent the user talks to, and of no other

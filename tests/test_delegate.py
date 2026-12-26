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


def test_a_sub_agent_may_not_overwrite_what_it_has_seen_in_part(tmp_path):
    (tmp_path / "big.txt").write_text("".join(f"{i} " + "가" * 60 + "\n" for i in range(900)))
    run = Run(tmp_path, [calls(("delegate", {"title": "줄이기", "task": "big.txt 를 정리한다"})), calls(("read_file", {"path": "big.txt"})), calls(("write_file", {"path": "big.txt", "content": "정리함\n"})), says("못 했다"), says("못 했습니다.")], work=False)
    run()
    assert len((tmp_path / "big.txt").read_text().splitlines()) == 900 and any("끝까지 본 기록이 없" in t for t in run.texts(3))


def test_a_sub_agent_that_breaks_off_says_what_it_leaves(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    run = Run(tmp_path, [give("a"), edit("a"), ValueError("400 the prompt is no good"), says("a.py 까지 고쳤습니다.")])
    run()
    report = run.texts(3)[-1]
    assert "도중에 멈췄다(ValueError: 400" in report and "a.py" in report and "남은 것만 이어서" in report and any(p.endswith("초") and "멈춤" in p for p in run.phases)


def test_what_the_user_says_meanwhile_reaches_every_sub_agent(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    said = []
    look = lambda messages: (said.append("a.py 는 건드리지 마"), calls(("read_file", {"path": "a.py"})))[1]
    run = Run(tmp_path, [give("a"), look, says("건드리지 않았다"), says("건드리지 않았습니다.")], work=False, inbox=lambda: [said.pop()] if said else [])
    run()
    inside, after = "\n".join(run.texts(2)), "\n".join(run.texts(3))
    assert "사용자가 이렇게 말했다" in inside and "a.py 는 건드리지 마" in inside and "a.py 는 건드리지 마" in after and "새로 시키는 일은 본 에이전트가" not in after


def test_the_tokens_of_a_sub_agent_count():
    from types import SimpleNamespace

    from langchain_core.messages import AIMessage

    from koda.notes import AT_WORK
    from koda.tui.tool_handler import ToolActivityHandler
    got = []
    handler = ToolActivityHandler(got.append)
    said = AIMessage("", usage_metadata={"input_tokens": 100, "output_tokens": 7, "total_tokens": 107}, additional_kwargs={"reasoning_content": "생각"})
    token = AT_WORK.set("ka")
    try:
        handler.on_llm_end(SimpleNamespace(generations=[[SimpleNamespace(message=said)]]), run_id="1")
    finally:
        AT_WORK.reset(token)
    assert [(type(m).__name__, m.input_tokens, m.output_tokens) for m in got] == [("UsageUpdate", 100, 7)]


@pytest.mark.parametrize("side_by_side", [True, False])
def test_one_that_waits_for_its_turn_hears_it_too(ws, side_by_side):
    import asyncio
    typed, said, first = ["세 번째 줄은 건드리지 마"], [], []

    def server(messages):
        who = piece(messages)
        if not who:
            return says("끝") if any(m.type == "tool" for m in messages) else give("a", "b")
        if who in (first or [who]):         # while it works the user says something, and the other one has not begun
            first[:] = [who]
            said.extend(typed)
            typed.clear()
            return says("첫째 끝")
        return says("들었다" if any("세 번째 줄은 건드리지 마" in m.text for m in messages) else "못 들었다")

    run = Run(ws, [server], work=False, inbox=lambda: [said.pop()] if said else [])
    run.agent._places = asyncio.Semaphore(1)
    if side_by_side:
        run.agent.loop.calls.at_once = frozenset({"delegate"})
    run()
    reports = [e.data["content"] for e in run.transcript.entries if e.kind == "tool"]
    assert "들었다" in reports and "못 들었다" not in reports


def test_a_report_that_speaks_of_failures_is_no_failure():
    from koda.agent.toollog import is_error
    assert not is_error("실패하던 테스트 3건을 고쳤다") and is_error("실패: old 를 찾지 못했다") and is_error("실패(앵커 불일치): a.py")


def test_the_screen_can_tell_whose_call_it_is(ws):
    from koda.notes import agent_key
    from koda.tui.tool_handler import ToolActivityHandler
    seen = []
    run = Run(ws, [give("a"), edit("a"), says("끝"), says("다 했다")], callbacks=[ToolActivityHandler(seen.append)])
    run()
    key = agent_key("a 고치기", "a.py 의 x 를 2 로 바꾼다")
    starts = [(m.name, m.title, m.agent, m.starts) for m in seen if type(m).__name__ == "ToolStart"]
    assert starts == [("delegate", "a 고치기", "", key), ("edit_file", "수정 · a.py", key, "")]
    assert [type(m).__name__ for m in seen].count("ReplyStart") == 2           # of the agent the user talks to, and of no other

"""Sub-agents that are given a piece of the work: a conversation of their own, the same rules, and only the report comes back."""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from harness import PNG, Run, calls, says
from langchain_core.tools import tool

from koda.approvals import Changed, SessionApprover
from koda.artifacts import ArtifactStore, Drawn
from koda.notes import AT_WORK
from koda.says import says as in_words
from koda.session import Session
from koda.transcript import Transcript


@pytest.fixture
def ws(tmp_path):
    for name in "ab":
        (tmp_path / f"{name}.py").write_text("x = 1\n")
    return tmp_path


def give(*names):
    return calls(*(("delegate", {"title": f"{n} 고치기", "task": f"{n}.py 의 x 를 2 로 바꾼다"}) for n in names))


def edit(name, new="x = 2"):
    return calls(("edit_file", {"path": f"{name}.py", "old": "x = 1", "new": new}))


def told(run, *states) -> list[dict]:
    """What the screen has heard of the sub-agents."""
    events = [json.loads(p.partition(":")[2]) for p in run.phases if p.startswith("agent:")]
    return [e for e in events if not states or e["state"] in states]


def piece(messages) -> str:
    """Which piece the sub-agent asked has, "" for the agent itself."""
    first = messages[1].text
    return first.split("[Your work: ")[1][0] if "[Your work: " in first else ""


def test_a_piece_of_work_is_done_and_only_its_report_comes_back(ws):
    run = Run(ws, [give("a"), edit("a"), says("a.py 를 고쳤고 확인했다"), says("다 고쳤다")], task="a.py 와 b.py 의 x 를 2 로. 이름은 그대로")
    r = run()
    assert r["answer"] == "다 고쳤다" and r["verdict"] == "pass" and (ws / "a.py").read_text() == "x = 2\n"
    of_it, main = run.model.requests[1], run.model.requests[3]
    assert "이름은 그대로" in of_it[1].text and "a.py 의 x 를 2 로 바꾼다" in of_it[1].text and "You are a sub-agent of koda" in of_it[0].text
    assert main[-1].text == "a.py 를 고쳤고 확인했다\n\n(koda: sub-agent · finished its work · tool calls: 1 · files changed with the edit tools: a.py)" and not any("Edited" in m.text for m in main)
    assert "M a.py" in run.model.judged[0] and "edit_file" in run.model.judged[0]            # the verifier sees what it did
    assert "delegate" in run.agent.loop.calls.tools and [re.sub(r" · \d+초$", "", said) for p in run.phases if p.startswith("agent:") and (said := in_words(p))] == ["하위 에이전트 · a 고치기 · 시작", "하위 에이전트 · a 고치기 · 끝남 · 도구 1번"]


def test_a_sub_agent_cannot_set_others_to_work(ws):
    run = Run(ws, [give("a"), give("b"), says("혼자 했다"), says("끝")])
    run()
    assert "There is no tool 'delegate'" in run.model.requests[2][-1].text


def test_several_work_at_once(ws):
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
    assert run()["verdict"] == "pass" and (ws / "a.py").read_text() == (ws / "b.py").read_text() == "x = 2\n"
    assert before[0] == before[1] and run.agent.checkpoints.held(before[0], "a.py") == run.agent.checkpoints.held(before[0], "b.py") == b"x = 1\n"       # one picture from before both
    assert [m.text.partition(" · ")[0] for m in run.model.requests[-1] if m.type == "tool"] == ["a 끝\n\n(koda: sub-agent", "b 끝\n\n(koda: sub-agent"]
    assert [m.text.rpartition(": ")[2] for m in run.model.requests[-1] if m.type == "tool"] == ["a.py)", "b.py)"]           # each only what it has changed itself


def test_one_after_the_other_where_the_setting_says_so(ws):
    order = []

    def model(messages):
        name, last = piece(messages), messages[-1]
        if not name:
            return says("끝") if last.type == "tool" else give("a", "b")
        order.append(name)
        return says(f"{name} 끝") if last.type == "tool" else edit(name)

    Run(ws, [model], koda_agents_at_once=1)()
    assert order in (["a", "a", "b", "b"], ["b", "b", "a", "a"])


def test_their_questions_do_not_come_at_once(ws):
    from koda.approvals import SessionApprover
    asking, most, asked = [], [], []

    def ask(name, args, offers, stop, why):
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

    run = Run(ws, [model], SessionApprover(ask, ws))
    run()
    assert max(most) == 1 and sorted(asked) == [("edit_file", "a.py"), ("edit_file", "b.py")]        # nobody is asked about delegate itself
    assert (ws / "a.py").read_text() == "x = 2\n" and (ws / "b.py").read_text() == "x = 1\n"


def test_a_sub_agent_may_not_overwrite_what_it_has_seen_in_part(tmp_path):
    (tmp_path / "big.txt").write_text("".join(f"{i} " + "가" * 60 + "\n" for i in range(900)))
    hands_over = calls(("delegate", {"title": "줄이기", "task": "big.txt 를 정리한다"}))
    reads, writes = calls(("read_file", {"path": "big.txt"})), calls(("write_file", {"path": "big.txt", "content": "정리함\n"}))
    run = Run(tmp_path, [hands_over, reads, writes, says("못 했다"), says("못 했습니다.")])
    run()
    assert len((tmp_path / "big.txt").read_text().splitlines()) == 900 and any("there is no record that you have seen all of it" in t for t in run.texts(3))


def test_a_sub_agent_that_breaks_off_says_what_it_leaves(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    run = Run(tmp_path, [give("a"), edit("a"), ValueError("400 the prompt is no good"), says("a.py 까지 고쳤습니다.")])
    run()
    report = run.texts(3)[-1]
    assert "could not leave a report (ValueError: 400" in report and "Files changed with the edit tools: a.py" in report and "go on only with what is left" in report and told(run, "breaks")[0]["why"] == "ValueError: 400 the prompt is no good"
    assert "the last thing that the sub-agent said" not in report


def test_the_last_words_of_one_that_breaks_off_are_not_lost(ws):
    look = calls(("read_file", {"path": "a.py"}), text="원인은 a.py 의 첫 줄입니다.")
    run = Run(ws, [give("a"), look, ValueError("400 the prompt is no good"), says("알았다")])
    run()
    assert "This is the last thing that the sub-agent said. It is not confirmed: 원인은 a.py 의 첫 줄입니다." in run.texts(3)[-1]


def test_a_report_says_what_koda_knows_of_the_work(ws):
    (ws / "c.py").write_text("x = 3\n")
    work = calls(("edit_file", {"path": "a.py", "old": "x = 1", "new": "x = 2"}), ("edit_file", {"path": "b.py", "old": "nowhere", "new": ""}), ("delete_path", {"path": "c.py"}), ("run_command", {"command": "touch d.py"}))
    run = Run(ws, [give("a"), work, says("했다"), says("끝")], max_calls=4)
    run()
    assert run.texts(3)[-1] == "했다\n\n(koda: sub-agent · reached the limit of tool calls, so it got only this far and reported · tool calls: 4 · files changed with the edit tools: a.py, c.py)"         # no edit that failed, and nothing of what the command did
    circles = Run(ws, [calls(("explore", {"question": "어디?"})), *[calls(("read_file", {"path": "a.py"}))] * 24, says("못 찾았다"), says("끝")], work=False)
    circles()
    assert "only repeated the same calls" in circles.texts(-1)[-1] and "changed with the edit tools" not in circles.texts(-1)[-1]           # an explorer changes none


def test_what_a_sub_agent_has_cost_is_kept(ws):
    paid = lambda reply, i, known, o: reply.model_copy(update={"usage_metadata": {"input_tokens": i, "output_tokens": o, "total_tokens": i + o, "input_token_details": {"cache_read": known}}})
    run = Run(ws, [give("a"), paid(edit("a"), 1000, 0, 50), paid(says("했다"), 1200, 1000, 20), says("끝")])
    run()
    begins, ends = [e.data for e in run.transcript.entries if e.kind == "agent"]
    assert begins == {"id": "a1", "role": "worker", "title": "a 고치기", "call": begins["call"]}
    assert ends == {"id": "a1", "ended": "done", "calls": 1, "files": ["a.py"], "tokens": {"input": 1200, "cached": 1000, "output": 70}}
    assert [m.type for m in run.transcript.view()] == ["human", "ai", "tool", "ai"]          # no server hears of it


def test_what_the_user_says_meanwhile_reaches_every_sub_agent(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    said = []
    look = lambda messages: (said.append("a.py 는 건드리지 마"), calls(("read_file", {"path": "a.py"})))[1]
    run = Run(tmp_path, [give("a"), look, says("건드리지 않았다"), says("건드리지 않았습니다.")], inbox=lambda: [said.pop()] if said else [])
    run()
    inside, after = "\n".join(run.texts(2)), "\n".join(run.texts(3))
    assert "the user said this" in inside and "a.py 는 건드리지 마" in inside and "a.py 는 건드리지 마" in after and "New work that the user asks for is done by the main agent" not in after


def test_what_only_a_sub_agent_has_heard_is_not_lost_when_the_turn_ends_there(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    said = []
    look = lambda messages: (said.append("b.py 도 고쳐줘"), calls(("read_file", {"path": "a.py"})))[1]
    stop = lambda messages: (_ for _ in ()).throw(KeyboardInterrupt)
    run = Run(tmp_path, [give("a"), look, stop], work=False, inbox=lambda: [said.pop()] if said else [])
    with pytest.raises(KeyboardInterrupt):
        run()
    assert "b.py 도 고쳐줘" in run.texts()[-1] and run.transcript.asked == "고쳐줘\n\nb.py 도 고쳐줘"       # from where it goes back to the prompt


def test_a_sub_agent_knows_what_it_has_changed_also_when_it_could_write_no_memo(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "big.txt").write_text("한 줄의 이야기\n" * 900)

    def server(messages):
        if "the memo that you write now" in messages[-1].text:
            return ValueError("no such tool_choice")
        if not piece(messages) and "Your work" not in messages[1].text:
            return says("끝") if messages[-1].type == "tool" else give("a")
        if not run.log.edited:
            return edit("a")
        n = len(run.log.calls)
        return calls(("read_file", {"path": "big.txt", "offset": n})) if n < 30 else says("다 했다")

    run = Run(tmp_path, [server], work=False, window=32_000, memo=None)
    run()
    summaries = [m.text for r in run.model.requests for m in r if "The request you are working on now" in m.text]
    assert summaries and all("Done so far: files changed with the edit tools: a.py" in text and "a.py 의 x 를 2 로 바꾼다" in text for text in summaries)


def test_one_that_waits_for_its_turn_hears_it_too(ws):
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

    run = Run(ws, [server], inbox=lambda: [said.pop()] if said else [], koda_agents_at_once=1)
    run()
    reports = [e.data["content"].partition("\n")[0] for e in run.transcript.entries if e.kind == "tool"]
    assert "들었다" in reports and "못 들었다" not in reports


def test_a_report_that_begins_with_a_failure_is_none(ws):
    run = Run(ws, [give("a"), edit("a"), says("Error: 로 시작하던 문구 3건을 고쳤다"), says("다 고쳤다")])
    run()
    assert [(name, ok) for name, _, ok, _ in run.log.calls] == [("edit_file", True), ("delegate", True)] and run.texts(3)[-1].startswith("Error: 로 시작하던")


def test_the_pictures_of_a_sub_agent_come_with_its_report(ws):
    # Every screenshot of a server's tool has the same name, and they are different pictures all the same.
    looks = [PNG + b"1", PNG + b"2", PNG + b"1"]

    @tool(response_format="content_and_artifact")
    async def draw() -> tuple:
        """Draws."""
        return "그렸다", Drawn(looks.pop(0), "home")

    run = Run(ws, [give("a"), calls(("draw", {})), calls(("draw", {})), calls(("draw", {})), says("그렸고 확인했다"), says("끝")], extra_tools=[draw], store=ArtifactStore(ws, "s"))
    run()
    told = [Path(p.partition(":")[2]).read_bytes()[-1:] for p in run.phases if p.startswith("picture:")]
    report, = [e for e in run.transcript.entries if e.kind == "tool"]
    assert told == [b"2", b"1"] and len(report.data["pictures"]) == 2 and run.phases.index(next(p for p in run.phases if p.startswith("picture:"))) > run.phases.index(next(p for p in run.phases if '"ends"' in p))


def test_the_time_of_one_does_not_count_its_wait_and_its_name_no_secret(ws, monkeypatch):
    clock, key = [100.0], "sk-proj-" + "Ab3dE6gH9jK2" * 4
    monkeypatch.setattr("koda.agent.crew.time", SimpleNamespace(monotonic=lambda: clock[0]))

    def model(messages):
        if "하나" in messages[1].text or "둘" in messages[1].text:
            clock[0] += 50
            return says("했다")
        return says("끝") if messages[-1].type == "tool" else calls(("delegate", {"title": f"{key} 를 쓰는 곳", "task": "하나"}), ("delegate", {"title": "b", "task": "둘"}))

    run = Run(ws, [model], koda_agents_at_once=1, work=False)
    run()
    assert [e["seconds"] for e in told(run, "ends")] == [50, 50] and [e["title"].partition(" ")[2] for e in told(run, "ends")] == ["를 쓰는 곳", ""] and key[:20] not in str(run.phases)


def test_nobody_is_said_to_wait_for_what_was_allowed_for_the_session(ws):
    asked = []

    def ask(name, args, offers, stop, why):
        asked.append(args["path"])
        return offers[0]            # for the session

    run = Run(ws, [lambda messages: (edit(piece(messages)) if messages[-1].type != "tool" else says("했다")) if piece(messages) else says("끝") if messages[-1].type == "tool" else give("a", "b")], SessionApprover(ask, ws), koda_agents_at_once=1)
    run()
    assert asked == ["a.py"] and [e["title"] for e in told(run, "asks", "goes_on")] == ["a 고치기"] * 2 and (ws / "b.py").read_text() == "x = 2\n"


@pytest.mark.parametrize("finish", ["length", "content_filter"])
def test_a_report_that_was_cut_off_is_not_told_as_the_end_of_the_work(ws, finish):
    cut = says("a.py 를 고쳤고 이제")
    cut.response_metadata = {"finish_reason": finish}
    run = Run(ws, [lambda messages: cut if piece(messages) else says("끝") if messages[-1].type == "tool" else give("a")])
    run()
    report = next(m.text for m in run.model.requests[-1] if m.type == "tool")
    assert "its answer broke off in the middle, so it reported only this far" in report and "finished its work" not in report and told(run, "ends")[0]["how"] == "cut"


def test_a_full_disk_at_the_end_of_a_sub_agent_costs_no_report(ws, monkeypatch):
    add = Transcript.add

    def full(self, kind, **data):
        if kind == "end" and self.path.parent.name == "s" and "agents" in str(self.path) or kind == "agent" and "ended" in data:
            raise OSError(28, "No space left on device")
        return add(self, kind, **data)
    monkeypatch.setattr(Transcript, "add", full)
    run = Run(ws, [give("a"), edit("a"), says("a 를 고쳤다"), says("끝")], session=Session(ws, "s"))
    run()
    assert "a 를 고쳤다" in run.texts(-1)[-1] and "files changed with the edit tools: a.py" in run.texts(-1)[-1] and told(run, "ends")


def test_a_file_outside_of_the_project_is_named_too(ws, tmp_path_factory):
    out = Path("/tmp") / f"koda-test-{os.getpid()}.md"
    try:
        run = Run(ws, [give("a"), calls(("write_file", {"path": str(out), "content": "찾은 것"})), says("적었다"), says("끝")])
        run()
        assert f"files changed with the edit tools: {out}" in run.texts(-1)[-1] and run.log.edited == []
    finally:
        out.unlink(missing_ok=True)


def test_the_agent_hears_whose_command_the_person_has_changed_and_that_it_has_run(ws):
    def model(messages):
        if not piece(messages):
            return says("끝") if messages[-1].type == "tool" or "has already been run there" in messages[-1].text else give("a", "b")
        return calls(("run_command", {"command": "touch theirs"})) if piece(messages) == "a" and not any(m.type == "tool" for m in messages) else says("했다")

    run = Run(ws, [model], lambda name, args, why="": Changed("touch mine") if args.get("command") == "touch theirs" else True, koda_agents_at_once=1)
    run()
    assert (ws / "mine").exists() and run.texts(-1)[-1].startswith("$ touch theirs\n→ $ touch mine\n") and 'a command of the sub-agent "a 고치기"' in run.texts(-1)[-1] and "has already been run there" in run.texts(-1)[-1]


def test_the_screen_hears_what_becomes_of_each(ws):
    answers = {"a.py": True, "b.py": False}
    whose = []

    def model(messages):
        name, last = piece(messages), messages[-1]
        if not name:
            return says("끝") if last.type == "tool" else give("a", "b")
        return says(f"{name} 끝") if last.type == "tool" else edit(name)

    run = Run(ws, [model], lambda name, args, why="": whose.append(AT_WORK.get()) or answers[args["path"]], koda_agents_at_once=1)
    run()
    a, b = [[e for e in told(run) if e["title"] == f"{name} 고치기"] for name in "ab"]
    assert [e["state"] for e in a] == ["begins", "asks", "goes_on", "ends"] and [e["state"] for e in b] == ["waits", "begins", "asks", "goes_on", "ends"]
    assert a[1]["what"] == "a.py" and (a[-1]["files"], b[-1]["files"]) == (["a.py"], []) and a[-1]["how"] == "done" and whose == [a[0]["key"], b[0]["key"]]       # the question can say who asks


def test_one_that_is_stopped_has_not_failed(ws):
    async def main():
        run = Run(ws, [give("a"), calls(("run_command", {"command": "sleep 20"}))])
        task = asyncio.create_task(run.go())
        while not run.log._pending or not told(run, "begins"):
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return run
    run = asyncio.run(main())
    assert [e["state"] for e in told(run)][-1] == "stopped" and [e.data.get("ended") for e in run.transcript.entries if e.kind == "agent"] == [None, "stopped"]


def test_an_empty_report_is_a_failure_for_the_screen_too(ws):
    run = Run(ws, [give("a"), says(""), says(""), says("끝")])
    run()
    assert told(run, "ends", "breaks")[0]["state"] == "breaks" and told(run, "breaks")[0]["why"] == "보고를 남기지 않음"


def test_the_screen_can_tell_whose_call_it_is(ws):
    from koda.tui.tool_handler import ToolActivityHandler
    seen = []
    twice = calls(*[("delegate", {"title": "같은 일", "task": "a.py 를 본다"})] * 2)
    look = lambda messages: says("끝") if messages[-1].type == "tool" else calls(("read_file", {"path": "a.py"}))
    run = Run(ws, [twice, look, look, look, look, says("다 했다")], work=False, callbacks=[ToolActivityHandler(seen.append)])
    run()
    one, two = [e["key"] for e in told(run, "begins")]
    starts = [(m.name, m.about, m.agent, m.starts) for m in seen if type(m).__name__ == "ToolStart"]
    assert sorted(starts) == sorted([("delegate", "같은 일", "", one), ("delegate", "같은 일", "", two), ("read_file", "a.py", one, ""), ("read_file", "a.py", two, "")]) and one != two
    assert [type(m).__name__ for m in seen].count("ReplyStart") == 2           # of the agent the user talks to, and of no other

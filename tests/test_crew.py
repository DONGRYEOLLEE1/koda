"""A sub-agent that has reported can be given more to do, with all it knows: in the same request, in a later one, and by a koda that was started anew."""
from __future__ import annotations

import asyncio
import json
import shutil

import pytest
from harness import Run, calls, says

from koda.approvals import SessionApprover
from koda.config import store_of
from koda.session import Session

READ, EDIT = calls(("read_file", {"path": "a.py"})), calls(("edit_file", {"path": "a.py", "old": "x = 1", "new": "x = 2"}))
EXPLORE, DELEGATE = calls(("explore", {"question": "a.py 에 뭐가 있나"})), calls(("delegate", {"title": "a 고치기", "task": "a.py 의 x 를 2 로"}))


def more(agent="a1", message="이제 b.py 도 봐라"):
    return calls(("follow_up", {"agent": agent, "message": message}))


@pytest.fixture
def ws(tmp_path):
    for name in "ab":
        (tmp_path / f"{name}.py").write_text("x = 1\n")
    return tmp_path


def stopped(run, when) -> None:
    """Ctrl+C at a moment."""
    async def main():
        task = asyncio.create_task(run.go())
        while not when():
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(asyncio.wait_for(main(), 20))


def test_it_goes_on_with_what_it_knows(ws):
    run = Run(ws, [EXPLORE, READ, says("x 하나다"), more(), says("b.py 도 같다"), says("둘 다 같다")])
    run()
    first, again = run.model.requests[1], run.model.requests[4]
    assert [m.content for m in again[:len(first)]] == [m.content for m in first] and run.model.options[4] == run.model.options[1]          # what the server has in its cache still holds
    assert "x 하나다" in again[4].text and again[-1].text == "이제 b.py 도 봐라" and run.texts(-1)[-1] == "b.py 도 같다\n\n(koda: a1 · 끝까지 했다 · 도구 호출 0번)"
    assert "write_file" not in str(again[0].text) and run.agent.session.sub_agents.ids == ["a1"]


def test_an_explorer_stays_one_and_a_worker_hears_the_new_request(ws):
    tries = calls(("write_file", {"path": "a.py", "content": "y"}))
    run = Run(ws, [calls(*[(c["name"], c["args"]) for m in (EXPLORE, DELEGATE) for c in m.tool_calls]), says("x 다"), says("했다"), more("a1"), tries, says("못 고친다"), more("a2", "b.py 도"), says("했다"), says("끝")], task="x 를 2 로 바꿔줘")
    run()
    assert "'write_file' 도구는 없다" in run.texts(5)[-1] and (ws / "a.py").read_text() == "x = 1\n"
    assert "x 를 2 로 바꿔줘" in run.texts(7)[-1] and run.texts(7)[-1].endswith("[네가 앞에서 한 일에 이어서 할 일]\nb.py 도")


@pytest.mark.parametrize("anew", [False, True])
def test_a_later_request_and_another_koda_can_go_on_with_it(ws, anew):
    session = Session(ws, "s")
    Run(ws, [DELEGATE, READ, EDIT, says("바꿨다"), says("바꿨습니다")], session=session)()
    (ws / "a.py").write_text("x = 3\n")          # by the user, meanwhile
    session.transcript.note("undone", "(koda: 되돌렸다)")
    session.save()
    if anew:
        session = Session.load(ws, "s")
    run = Run(ws, [more(message="왜 2 로 했어?"), says("그렇게 시켜서"), says("그렇습니다")], session=session, task="왜 2 야?")
    run()
    [*_, last], texts = run.model.requests[1], "\n".join(run.texts(1))
    assert "a.py 의 x 를 2 로" in texts and "바꿨다" in texts and last.text.endswith("왜 2 로 했어?")
    assert "바뀌었거나 없어진 파일이 1개 있다. 필요하면 다시 읽어라: a.py" in last.text and "(koda: 되돌렸다)" in last.text and "왜 2 야?" in last.text


def test_what_an_explorer_has_read_in_part_counts_too(ws):
    (ws / "long.txt").write_text("줄\n" * 5000)
    run = Run(ws, [EXPLORE, calls(("read_file", {"path": "long.txt", "limit": 10})), lambda messages: (ws / "long.txt").write_text("다른 줄\n") and says("봤다"), more(), says("다시 봤다"), says("끝")])
    run()
    assert "필요하면 다시 읽어라: long.txt" in run.texts(4)[-1]


def test_an_id_nobody_has_and_one_that_is_at_work(ws):
    run = Run(ws, [more("a7"), DELEGATE, says("했다"), more("b"), says("끝")])
    run()
    assert "'a7' 라는 하위 에이전트는 없다" in run.texts(1)[-1] and run.texts(1)[-1].endswith("없음)") and "- a1 · a 고치기 · 끝까지 했다" in run.texts(4)[-1]
    twice = calls(("follow_up", {"agent": "a1", "message": "하나"}), ("follow_up", {"agent": "a1", "message": "둘"}))
    run = Run(ws, [DELEGATE, says("했다"), twice, says("했다"), says("끝")])
    run()
    assert sorted("아직 앞의 일을 하고 있다" in m.text for m in run.model.requests[-1][-2:]) == [False, True]


def test_after_a_stop_the_next_request_begins_with_who_was_at_work(ws):
    session, both = Session(ws, "s"), calls(("delegate", {"title": "빠른 일", "task": "하나"}), ("delegate", {"title": "느린 일", "task": "둘"}))

    def model(messages):
        if "하나" in messages[1].text:
            return says("빠른 일 끝")
        return calls(("run_command", {"command": "sleep 30"})) if "둘" in messages[1].text else both

    run = Run(ws, [model], session=session)
    stopped(run, lambda: any(name == "run_command" for name, _ in run.log._pending.values()) and [e for e in session.transcript.entries if e.data.get("ended") == "done"])
    assert [("빠른 일 끝" in e.data["content"], e.data.get("fate")) for e in session.transcript.entries if e.kind == "tool"] == [(True, None), (False, "cut")]         # what is finished counts
    run = Run(ws, [more("a2", "마저 해"), says("마저 했다"), says("끝")], session=session)
    run()
    note = next(m.text for m in run.model.requests[0] if "보고가 너에게 전해지지 않은" in m.text)
    assert "- a2 · 느린 일 · 사용자가 중단했다" in note and "a1" not in note and "끝나기 전에 멈췄다" in "\n".join(run.texts(1)) and run.texts(2)[-1].startswith("마저 했다")
    run = Run(ws, [says("네")], session=session, work=False)
    run()
    assert "전해지지 않은" not in run.texts()[-1]           # it hears of that once


def test_after_a_kill_a_report_that_was_finished_is_not_lost(ws, tmp_path_factory):
    session, both = Session(ws, "s"), calls(("explore", {"question": "하나"}), ("delegate", {"title": "느린 일", "task": "둘"}))
    store, kept = store_of(ws), tmp_path_factory.mktemp("killed") / "store"

    def model(messages):
        if messages[1].text == "하나":
            return says("찾은 것은 열쇠다")
        if "둘" not in messages[1].text:
            return says("끝") if messages[-1].type == "tool" else both
        if messages[-1].type == "tool":         # in the middle of its work: what a kill would leave on the disk
            session._write()
            shutil.copytree(store, kept)
            return says("했다")
        return READ

    Run(ws, [model], session=session)()
    lines = (kept / "sessions/s.jsonl").read_text().splitlines()
    at = next(n for n, line in enumerate(lines) if json.loads(line)["kind"] == "tool")
    (kept / "sessions/s.jsonl").write_text("\n".join(line for n, line in enumerate(lines) if n != at) + "\n")          # and the first report had not come through yet
    shutil.rmtree(store)
    shutil.copytree(kept, store)
    again = Session.load(ws, "s")
    with again.working():
        run = Run(ws, [more("a2", "마저 해"), says("했다"), says("끝")], session=again)
        run()
    note = next(m.text for m in run.model.requests[0] if "전해지지 않은" in m.text)
    assert "- a1 · 하나 · 끝까지 했다\n찾은 것은 열쇠다" in note and "- a2 · 느린 일 · koda 가 꺼져 끊겼다" in note
    assert "koda 가 꺼졌다" in "\n".join(run.texts(1)) and run.texts(2)[-1].startswith("했다")


def test_a_summary_names_those_that_can_go_on(ws):
    run = Run(ws, [DELEGATE, says("했다"), says("끝")])
    run()
    assert "follow_up 으로 이어서 시킬 수 있는 하위 에이전트:\n- a1 · a 고치기 · 끝까지 했다" in run.agent._running()


def test_its_work_is_asked_about_judged_and_undone_like_any_other(ws):
    asked = []
    approver = SessionApprover(lambda name, args, offers, stop, why: asked.append(name) or True, ws)
    run = Run(ws, [DELEGATE, says("봤다"), more("a1", "고쳐라"), EDIT, says("고쳤다"), says("끝")], approver)
    run()
    assert asked == ["edit_file"] and run.log.edited == ["a.py"] and "edit_file" in run.model.judged[0] and run.log.checkpoint and list(run.log.edits) == ["a.py"]
    assert run.texts(-1)[-1].endswith("(koda: a1 · 끝까지 했다 · 도구 호출 1번 · 수정 도구로 바꾼 파일: a.py)")


def test_they_go_with_their_session(ws):
    session = Session(ws, "s")
    Run(ws, [DELEGATE, says("했다"), says("끝")], session=session)()
    session.save()
    assert (session.sub_agents.folder / "a1.jsonl").is_file() and [p.name for p in Session.files(ws)] == ["s.json"]
    Session.delete(ws, "s")
    assert not session.sub_agents.folder.exists()

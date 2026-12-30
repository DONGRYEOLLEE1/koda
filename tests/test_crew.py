"""The report of a sub-agent is not lost when the user stops the turn, or when koda is gone before the agent has heard it."""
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


def test_after_a_stop_the_next_request_begins_with_who_was_at_work(ws):
    session, both = Session(ws, "s"), calls(("delegate", {"title": "빠른 일", "task": "하나"}), ("delegate", {"title": "느린 일", "task": "둘"}))

    def model(messages):
        if "하나" in messages[1].text:
            return says("빠른 일 끝")
        return calls(("run_command", {"command": "sleep 30"})) if "둘" in messages[1].text else both

    run = Run(ws, [model], session=session)
    stopped(run, lambda: any(name == "run_command" for name, _ in run.log._pending.values()) and [e for e in session.transcript.entries if e.data.get("ended") == "done"])
    assert [("빠른 일 끝" in e.data["content"], e.data.get("fate")) for e in session.transcript.entries if e.kind == "tool"] == [(True, None), (False, "cut")]         # what is finished counts
    run = Run(ws, [says("끝")], session=session)
    run()
    note = next(m.text for m in run.model.requests[0] if "whose report has not reached you" in m.text)
    assert "\n- 느린 일 · stopped by the user)" in note and "빠른 일" not in note
    run = Run(ws, [says("네")], session=session, work=False)
    run()
    assert "has not reached you" not in run.texts()[-1]           # it hears of that once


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
        run = Run(ws, [says("끝")], session=again)
        run()
    note = next(m.text for m in run.model.requests[0] if "has not reached you" in m.text)
    assert "- 하나 · finished its work\n찾은 것은 열쇠다\n- 느린 일 · broke off when koda was closed" in note


def test_they_go_with_their_session(ws):
    session = Session(ws, "s")
    Run(ws, [DELEGATE, says("했다"), says("끝")], session=session)()
    session.save()
    assert (session.sub_agents.folder / "a1.jsonl").is_file() and [p.name for p in Session.files(ws)] == ["s.json"]
    Session.delete(ws, "s")
    assert not session.sub_agents.folder.exists()


def test_those_that_were_still_waiting_are_told_as_not_begun(ws):
    session, three = Session(ws, "s"), calls(*(("delegate", {"title": f"일 {n}", "task": f"할 일 {n}"}) for n in range(3)))
    run = Run(ws, [lambda messages: calls(("run_command", {"command": "sleep 30"})) if "할 일" in messages[1].text else three], session=session, koda_agents_at_once=1)
    stopped(run, lambda: any(name == "run_command" for name, _ in run.log._pending.values()))
    run = Run(ws, [says("끝")], session=session)
    run()
    note = next(m.text for m in run.model.requests[0] if "whose report has not reached you" in m.text)
    assert "\n- 일 0 · stopped by the user\n- 일 1 · did not begin\n- 일 2 · did not begin)" in note


def test_an_id_that_comes_again_says_nothing_of_the_one_before(ws):
    session = Session(ws, "s")
    Run(ws, [EXPLORE, says("x 하나다"), says("끝")], session=session)()
    shutil.rmtree(session.sub_agents.folder)            # after 90 days
    log = session.transcript
    log.user("b 도")
    log.ai(calls(("delegate", {"title": "b 고치기", "task": "b"})))
    log.add("agent", id="a1", role="worker", title="b 고치기", call=log.entries[-1].data["calls"][0]["id"])
    log.mend()          # koda was killed in it
    run = Run(ws, [says("끝")], session=session)
    run()
    assert "- b 고치기 · broke off when koda was closed" in str(run.texts(0)) and "finished its work" not in str(run.texts(0)[-3:])

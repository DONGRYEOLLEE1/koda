"""The agent's own list of what there is to do. The user sees it, it outlives a cut, and nobody holds the agent to it."""
from __future__ import annotations

import pytest
from harness import Run, calls, invoke, says
from langchain_core.messages import ToolMessage

from koda.tools.recall import make_recall_tool
from koda.tools.todo import last_list
from koda.transcript import Transcript, answered_calls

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


def numbered(*items):
    reply = calls(*items)
    for n, call in enumerate(reply.tool_calls):
        call["id"] = str(n)
    return reply


@pytest.mark.parametrize("fate", ["declined", "never", "cut", ""])
def test_a_reused_number_cannot_restore_a_refused_list(tmp_path, fate):
    log = Transcript(tmp_path / "log.jsonl")
    log.user("First request")
    first = log.ai(numbered(todo("in_progress"), ("read_file", {"path": "one"})))
    read = log.tool(ToolMessage("one", name="read_file", tool_call_id="1"))
    taken = log.tool(ToolMessage("OK", name="todo_write", tool_call_id="0"))
    other = log.ai(numbered(todo("completed")))
    log.tool(ToolMessage("no", name="todo_write", tool_call_id="0", status="error", additional_kwargs={"fate": fate}))
    saved = Transcript.load(log.path)
    assert last_list(saved.entries) == [{"content": "일 1", "status": "in_progress"}]
    assert last_list(saved.entries[other.n:]) == []
    assert [saved.call_of(e) for _, _, e in answered_calls(saved.entries)] == [*reversed(first.data["calls"]), *other.data["calls"]]
    recall, = make_recall_tool(saved)
    text = invoke(recall, step=first.n)
    assert f"→ result [{taken.n}]" in text and f"→ result [{read.n}]" in text
    assert f"→ result [{other.n + 1}]" in invoke(recall, step=other.n)
    saved.ai(numbered(todo()))
    saved.tool(ToolMessage("OK", name="todo_write", tool_call_id="0"))
    assert last_list(saved.entries) == []


@pytest.mark.parametrize("both_results", [True, False])
def test_an_ambiguous_reply_cannot_restore_the_declined_list(tmp_path, both_results):
    log = Transcript(tmp_path / "log.jsonl")
    log.user("Plan")
    log.ai(numbered(todo("pending")))
    log.tool(ToolMessage("OK", name="todo_write", tool_call_id="0"))
    duplicate = numbered(todo("in_progress"), todo("completed"))
    duplicate.tool_calls[1]["id"] = "0"
    ambiguous = log.ai(duplicate)
    assert not log.open_calls()
    result = log.tool(ToolMessage("OK", name="todo_write", tool_call_id="0"))
    if both_results:
        log.tool(ToolMessage("no", name="todo_write", tool_call_id="0", status="error", additional_kwargs={"fate": "declined"}))
    before = log.path.read_bytes()
    saved = Transcript.load(log.path)
    assert saved.damaged and saved.entries[ambiguous.n].kind == "gone" and log.path.read_bytes() == before
    for history in log, saved:
        assert last_list(history.entries) == [{"content": "일 1", "status": "pending"}]
        assert not history.call_of(history.entries[result.n])
        assert not list(answered_calls(history.entries, only=history.entries[ambiguous.n]))
    assert [m.type for m in saved.view()] == ["human", "ai", "tool"]
    saved.ai(numbered(todo("completed")))
    saved.tool(ToolMessage("OK", name="todo_write", tool_call_id="0"))
    assert last_list(Transcript.load(log.path).entries) == [{"content": "일 1", "status": "completed"}]


@pytest.mark.parametrize("barrier", ["end", "user", "stopped", "ai", "gone"])
def test_a_late_result_cannot_close_a_call_from_an_earlier_reply(barrier):
    log = Transcript()
    old = log.ai(numbered(todo("in_progress")))
    if barrier == "stopped":
        log.note("stopped", "Stopped")
    elif barrier == "ai":
        log.ai(numbered(("read_file", {"path": "one"})))
    else:
        log.add(barrier, text="New")
    late = log.tool(ToolMessage("OK", name="todo_write", tool_call_id="0"))
    assert not log.call_of(late) and not last_list(log.entries)
    assert "→ result" not in invoke(make_recall_tool(log)[0], step=old.n)

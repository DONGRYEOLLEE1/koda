"""Regression cases for the handoff between a model reply, its tools and the end of the turn."""
from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import AIMessageChunk
from langchain_core.tools import tool

from harness import Run, calls, says
from koda.agent.replies import receive
from koda.approvals import SessionApprover
from koda.cli import _auto_approver, _exit_code
from koda.session import Session
from koda.session_turn import SessionTurn
from koda.tools.ask import make_ask_tool, reply
from koda.tools.undo import Undo
from koda.workspace import Workspace


def saved(ws, steps, *, task="Set x to 3 in a.py", **options):
    session = Session(ws)
    with session.working():
        turn = SessionTurn(session, task)
        turn.begin()
        run = Run(ws, steps, task=task, session=session, log=turn.log, **options)
        out = run()
        out.update(final=out["answer"], task=run.agent.loop.turn.words, empty_final=not out["answer"].strip(), tool_calls=len(run.log.calls))
        turn.finish(out)
    loaded = Session.load(ws, session.id)
    assert loaded.turns[-1]["verdict"] == out["verdict"]
    return run, loaded, _exit_code(out)


READ = ("read_file", {"path": "a.py"})
EDIT = ("edit_file", {"path": "a.py", "old": "x=1", "new": "x=3"})


@pytest.mark.parametrize("path", ["a.py", "absent.py"])
def test_a_read_does_not_stand_in_for_an_edit(tmp_path, path):
    target = tmp_path / "a.py"
    target.write_text("x=1")
    run, session, code = saved(tmp_path, [calls(("read_file", {"path": path})), says("I changed x to 3.")])
    assert target.read_text() == "x=1" and code == 1
    assert session.turns[-1]["verdict"] == "fail"
    assert run.agent.loop.turn.objections == ["no_work"]
    assert path in run.model.asked[-1] and not run.model.judged


def test_a_missing_edit_can_be_recovered_in_the_same_conversation(tmp_path):
    target = tmp_path / "a.py"
    target.write_text("x=1")
    run, _, code = saved(tmp_path, [calls(READ), says("Done."), calls(EDIT), says("Changed x.")])
    assert target.read_text() == "x=3" and code == 0
    assert run.agent.loop.turn.objections == ["no_work"] and len(run.model.judged) == 1


def test_a_supported_answer_after_inspection_does_not_need_an_edit(tmp_path):
    (tmp_path / "a.py").write_text("x=3")
    run, session, code = saved(tmp_path, [calls(READ), says("Already at 3.")], work=False)
    assert code == 0 and len(run.model.requests) == 2 and not run.model.judged
    assert not session.turns[-1].get("undo") and run.log.checkpoint is None


@pytest.mark.parametrize("options", [{"structured": False}, {"unseen": True, "work": False}])
def test_unknown_or_repeated_unsupported_claim_is_not_success(tmp_path, options):
    _, session, code = saved(tmp_path, [says("x is 3.")], **options)
    assert code == 3 and session.turns[-1]["verdict"] == "unverified"


def test_filter_keeps_partial_change_recoverable_and_does_not_call_model_again(tmp_path):
    async def stream():
        yield AIMessageChunk("", response_metadata={"finish_reason": "content_filter"})

    filtered = asyncio.run(receive(stream(), lambda _: None, lambda _: None))
    target = tmp_path / "a.py"
    target.write_text("x=1")
    run, session, code = saved(tmp_path, [calls(("edit_file", {**EDIT[1], "new": "x=2"})), filtered])
    assert target.read_text() == "x=2" and code == 3
    assert session.turns[-1]["verdict"] == "unverified" and len(run.model.requests) == 2
    assert not run.model.asked and not run.model.judged
    Undo(session).run()
    assert target.read_text() == "x=1"


def test_the_answer_reaches_the_model_before_the_next_effect(tmp_path):
    pending, target = [], tmp_path / "db.txt"

    def ask(question, options):
        pending.append(reply(question, "SQLite"))

    def inbox():
        batch = pending[:]
        pending.clear()
        return batch

    def after(messages):
        assert "SQLite" in messages[-1].text and not target.exists()
        assert [m.status for m in messages if m.type == "tool"] == ["success", "error", "error"]
        return calls(("write_file", {"path": "db.txt", "content": "SQLite"}))

    choose = ("ask_user", {"question": "Database?", "options": [{"label": "SQLite"}, {"label": "Postgres"}]})
    bad = ("write_file", {"path": "db.txt", "content": "Postgres"})
    run, session, code = saved(tmp_path, [calls(choose, bad, READ), after, says("SQLite")],
                               own_tools=make_ask_tool(ask, Workspace(tmp_path)), inbox=inbox, approver=_auto_approver)
    assert code == 0 and target.read_text() == "SQLite"
    assert [name for name, *_ in run.log.calls] == ["ask_user", "write_file"]
    assert not session.transcript.open_calls()
    assert "SQLite" in session.turns[-1]["task"]


@pytest.mark.parametrize("mode", ["manual", "listed", "session", "unattended"])
def test_approval_mode_does_not_decide_whether_local_changes_are_recorded(tmp_path, mode):
    @tool
    def mcp__docs__run() -> str:
        """Store a sample."""
        (tmp_path / "sample").write_text("ok")
        return "saved"

    permitted = []

    def approve(*args):
        permitted.append(args[0])
        return True

    approver = _auto_approver if mode == "unattended" else approve
    if mode == "session":
        approver = SessionApprover(approve, tmp_path)
        approver.grants.add(approver.grants.offers(mcp__docs__run.name, {})[0])
    run, session, code = saved(tmp_path, [calls((mcp__docs__run.name, {})), says("Saved.")],
                               task="Create sample.", approver=approver, extra_tools=[mcp__docs__run],
                               mcp_auto_approve=mcp__docs__run.name if mode == "listed" else "")
    assert code == 0 and bool(permitted) == (mode == "manual")
    assert run.log.checkpoint and len(run.model.judged) == 1 and "sample" in run.model.judged[0]
    assert session.turns[-1].get("undo", {}).get("record")
    Undo(session).run(others=True)
    assert not (tmp_path / "sample").exists()


def test_a_filtered_call_never_runs_or_retries(tmp_path):
    filtered = calls(("write_file", {"path": "never", "content": "partial"}), finish="content_filter")
    run, _, code = saved(tmp_path, [filtered, says("Done.")])
    assert code == 3 and not (tmp_path / "never").exists()
    assert not run.log.calls and len(run.model.requests) == 1


def test_read_evidence_reaches_the_checker_beyond_the_first_line(tmp_path):
    (tmp_path / "a.py").write_text("# pricing\n\ndef free(total):\n    return total >= 49123\n")
    run, _, code = saved(tmp_path, [calls(READ), says("49123")], task="What is the threshold?", work=False)
    assert "[Current tool results]" in run.model.asked[0]
    assert "return total >= 49123" in run.model.asked[0] and code == 0


@pytest.mark.parametrize("malformed", [False, True])
def test_an_incomplete_question_cannot_leave_a_write_behind(tmp_path, malformed):
    request = calls(("ask_user", {"question": "Which?", "options": []}), ("write_file", {"path": "x", "content": "assumed"}))
    q = request.tool_calls[0]
    if malformed:
        request.tool_calls.pop(0)
        request.invalid_tool_calls = [{"type": "invalid_tool_call", "name": "ask_user", "id": q["id"], "args": "{"}]
    else:
        request.additional_kwargs["cut_calls"] = [q["id"]]
    run, session, _ = saved(tmp_path, [request, says("Please choose.")], work=False,
                            own_tools=make_ask_tool(lambda *a: False, Workspace(tmp_path)))
    assert not (tmp_path / "x").exists() and not run.log.calls
    assert len([e for e in session.transcript.entries if e.kind == "tool"]) == 2
    assert not session.transcript.open_calls()


def test_the_next_request_can_distinguish_failed_and_skipped_calls(tmp_path):
    ask = ("ask_user", {"question": "Which?", "options": []})
    write = ("write_file", {"path": "never.txt", "content": "placeholder"})
    first, _, _ = saved(tmp_path, [calls(READ, ask, write), says("Which?")], work=False,
                        own_tools=make_ask_tool(lambda *a: False, Workspace(tmp_path)))
    later = Run(tmp_path, [says("No.")], transcript=first.transcript, task="Did you write it?", work=False)
    later()
    history = later.model.asked[0].partition("[Previous answer]")[0]
    assert "write_file(never.txt)" not in history
    assert 'read_file("path": "a.py"): failure' in history


def test_request_number_counts_questions_but_not_updates_and_survives_resume(tmp_path):
    first, session, _ = saved(tmp_path, [says("OK")], task="How?", work=False)
    pending = iter([[], ["Check b too."]])
    run = Run(tmp_path, [calls(READ), says("Missing.")], session=session, task="Does a exist?", inbox=lambda: next(pending, []), work=False)
    run()
    assert "Request 2 in this session" in run.model.requests[0][-1].text
    assert run.agent.loop.turn.words == "Does a exist?\n\nCheck b too."
    session.transcript.end()
    last = Run(tmp_path, [says("Done.")], session=session, task="Thanks", work=False)
    last()
    assert "Request 3 in this session" in last.model.requests[0][-1].text


def test_prior_shell_status_is_the_actual_process_exit(tmp_path):
    first = Run(tmp_path, [calls(("run_command", {"command": "exit 7"})), says("Failed.")])
    first()
    first.transcript.end()
    later = Run(tmp_path, [says("Seven.")], task="Exit code?", transcript=first.transcript, work=False)
    later()
    assert "run_command(exit 7): exit_code=7" in later.model.asked[0]


@pytest.mark.parametrize("leaving", [False, True])
def test_an_unchecked_answer_is_visible_as_unverified_after_interrupt_or_crash(tmp_path, leaving):
    from koda.facts import fact

    session = Session(tmp_path)
    turn = SessionTurn(session, "Change x.")
    with session.working():
        turn.begin()
        session.transcript.user(turn.task)
        session.transcript.ai(says("Changed."))
        if leaving:
            turn.interrupted(fact("end_stopped"), leaving=True)
    again = Session.load(tmp_path, session.id)
    assert again.so_far()[-1]["verdict"] == "unverified"
    with again.working():
        assert again.turns[-1]["answer"] == "Changed." and again.turns[-1]["verdict"] == "unverified"


def test_a_failed_edit_without_any_other_action_cannot_report_success_when_verification_is_off(tmp_path):
    (tmp_path / "a.py").write_text("no match")
    run, _, code = saved(tmp_path, [calls(EDIT), says("Changed.")], koda_verify=False)
    assert not run.model.judged and code == 3
    assert (tmp_path / "a.py").read_text() == "no match"

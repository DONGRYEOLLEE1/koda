"""Regression cases for the handoff between a model reply, its tools and the end of the turn."""
from __future__ import annotations

import asyncio
from threading import Event

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from harness import Run, calls, says
from koda.approvals import SessionApprover
from koda.cli import _auto_approver, _exit_code
from koda.facts import fact
from koda.session import Session
from koda.session_turn import SessionTurn
from koda.tools.ask import make_ask_tool
from koda.tools.edit import Editor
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


def test_undo_of_a_delegated_edit_keeps_the_change_made_during_approval(tmp_path):
    a, b = tmp_path / "a.py", tmp_path / "b.py"
    a.write_text("x=1")
    b.write_text("x=1\ny=1\n")
    user = b"x=1\r\ny=2\r\n"
    seen = []

    def approve(name, args):
        seen.append((args["path"], args["diff"]))
        if args["path"] == "b.py":
            b.write_bytes(user)
        return True

    give = ("delegate", {"title": "Update b", "task": "Set x to 3 in b.py"})
    steps = [calls(EDIT), calls(give), calls(("read_file", {"path": "b.py"})), calls(("edit_file", {**EDIT[1], "path": "b.py"})),
             says("Needs another approval."), says("Changed a only.")]
    run, session, _ = saved(tmp_path, steps, approver=approve)
    assert [path for path, _ in seen] == ["a.py", "b.py"]
    assert "changed while the user was looking" in run.texts(4)[-1]
    assert set(run.log.edits) == {"a.py"} and b.read_bytes() == user
    assert [c.path for c in Undo(session).plan().own] == ["a.py"]
    Undo(session).run()
    assert a.read_text() == "x=1" and b.read_bytes() == user


def test_default_undo_leaves_a_concurrent_change_when_an_approved_edit_is_cancelled(tmp_path, monkeypatch):
    path = tmp_path / "a.py"
    path.write_bytes(b"x=1\n")
    session = Session(tmp_path, "s")
    turn = SessionTurn(session, "Set x to 3")
    began, release = Event(), Event()
    make = Editor.make

    def blocked(editor, plan):
        began.set()
        assert release.wait(10)
        return make(editor, plan)

    async def cancel():
        run = Run(tmp_path, [calls(EDIT), says("Done.")], session=session, log=turn.log, task=turn.task)
        task = asyncio.create_task(run.go())
        try:
            assert await asyncio.to_thread(began.wait, 5)
            path.write_bytes(b"x=9\n")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            turn.interrupted(fact("end_stopped"))
        finally:
            release.set()

    monkeypatch.setattr(Editor, "make", blocked)
    with turn.running():
        asyncio.run(cancel())
    undo = Undo(Session.load(tmp_path, "s"))
    plan = undo.plan()
    assert not plan.own and [c.path for c in plan.others] == ["a.py"]
    assert undo.run() == ([], {"a.py": ""}) and path.read_bytes() == b"x=9\n"
    undo.run(others=True)
    assert path.read_bytes() == b"x=1\n"


@pytest.mark.parametrize("cut_after", ["request", "write", "result"])
def test_reopening_a_command_does_not_send_it_again(tmp_path, cut_after):
    session = Session(tmp_path)
    marker = tmp_path / "count"
    with session.working():
        session.begin("Append one mark")
        session.transcript.user("Append one mark")
        step = session.transcript.ai(calls(("run_command", {"command": "printf x >> count"})))
        if cut_after != "request":
            marker.write_bytes(b"x")
        if cut_after == "result":
            session.transcript.tool(ToolMessage("exit_code=0", name="run_command", tool_call_id=step.data["calls"][0]["id"]))
    loaded = Session.load(tmp_path, session.id)
    with loaded.working():
        report, = [e for e in loaded.transcript.entries if e.kind == "tool"]
        assert report.data["ok"] == (cut_after == "result")
        assert report.data.get("fate") == (None if cut_after == "result" else "cut")
        assert loaded.turns[-1]["verdict"] is None and loaded.turns[-1]["ended"]
        run = Run(tmp_path, [says("No rerun.")], task="What happened?", session=loaded, work=False)
        run()
        assert not run.log.calls and not loaded.jobs.all()
        assert marker.read_bytes() == b"x" if cut_after != "request" else not marker.exists()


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


SHELL = lambda command: ("run_command", {"command": command})


@pytest.mark.parametrize("call, code", [(READ, 0), (("read_file", {"path": "absent.py"}), 3), (SHELL("cat a.py"), 0), (SHELL("cat absent.py"), 3), (SHELL("diff a.py b.py"), 0), (SHELL("grep y a.py"), 0)])
def test_an_answer_that_comes_from_reading_stands_though_the_judge_cannot_see_all_of_it(tmp_path, call, code):
    (tmp_path / "a.py").write_text("x=3\n")
    (tmp_path / "b.py").write_text("x=4\n")
    run, session, ended = saved(tmp_path, [calls(call), says("x is 3.")], task="What is x?", work=False, unseen=True)
    assert ended == code and len(run.model.requests) == (2 if code == 0 else 3) and session.turns[-1]["verdict"] == (None if code == 0 else "unverified")


def test_a_repeated_unsupported_claim_is_not_success(tmp_path):
    _, session, code = saved(tmp_path, [says("x is 3.")], unseen=True, work=False)
    assert code == 3 and session.turns[-1]["verdict"] == "unverified"


@pytest.mark.parametrize("options, asked", [({"structured": False}, 0), ({"koda_verify": False, "unseen": True}, 0), ({}, 1)])
def test_an_answer_after_reading_has_no_verdict_where_nobody_checks_or_can(tmp_path, options, asked):
    (tmp_path / "a.py").write_text("x=3")
    run, session, code = saved(tmp_path, [calls(READ), says("x is 3.")], task="What is x?", **{"work": False, **options})
    assert code == 0 and session.turns[-1]["verdict"] is None and len(run.model.asked) == asked and len(run.model.requests) == 2
    assert ("verify" in run.phases) == (options.get("koda_verify", True))


def test_an_answer_after_reading_outlives_a_server_that_goes_away_at_the_next_reply(tmp_path):
    (tmp_path / "a.py").write_text("x=1")
    run = Run(tmp_path, [calls(READ), says("x is 1."), ValueError("gone")], task="Set x to 3 in a.py")
    out = run()
    assert (out["answer"], out["verdict"]) == ("x is 1.", "unverified") and "no_work" in run.agent.loop.turn.objections


def test_what_the_agent_knows_without_a_tool_reaches_the_check(tmp_path):
    (tmp_path / "AGENTS.md").write_text("The package manager is pnpm.")
    first, session, _ = saved(tmp_path, [says("Noted.")], task="The staging server is 10.0.0.7.", work=False)
    Run(tmp_path, [says("A different answer.")], session=session, task="Another question", work=False)()
    session.transcript.end()
    for steps in ([says("pnpm, and 10.0.0.7.")], [calls(("list_files", {})), says("pnpm, and 10.0.0.7.")]):          # a rule can also say what the agent has to leave for now
        run = Run(tmp_path, steps, session=session, task="Which package manager and which server?", work=False)
        run()
        session.transcript.end()
        assert all(known in run.model.asked[0] for known in ("The package manager is pnpm.", "The staging server is 10.0.0.7."))


def test_long_rules_do_not_push_out_what_was_read_before(tmp_path):
    (tmp_path / "AGENTS.md").write_text("Keep every line short and plain.\n" * 200)
    reads = [("read_file", {"path": f"src/a_folder_with_a_long_name/another_folder/module_{i}.py"}) for i in range(130)]
    for _, args in reads:
        (path := tmp_path / args["path"]).parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x=3")
    _, session, _ = saved(tmp_path, [*(calls(*reads[n:n + 13]) for n in range(0, 130, 13)), says("Read.")], task="Look at all modules.", work=False)
    session.transcript.end()
    run = Run(tmp_path, [says("x is 3 in module_40.")], session=session, task="What is x in module_40?", work=False)
    run()
    assert all(f"module_{i}.py" in run.model.asked[0] for i in range(130)) and "Keep every line short" in run.model.asked[0]


def test_the_judge_gets_a_file_the_request_names_though_an_earlier_one_has_read_it(tmp_path):
    (tmp_path / "a.py").write_text("x=1")
    (tmp_path / "BUGS.md").write_text("1. x has to be 3\n2. y is missing\n")
    _, session, _ = saved(tmp_path, [calls(("read_file", {"path": "BUGS.md"})), says("Two bugs.")], task="Read BUGS.md", work=False)
    session.transcript.end()
    run = Run(tmp_path, [calls(EDIT), says("Both are mended.")], session=session, task="Fix what is in BUGS.md")
    run()
    assert "2. y is missing" in run.model.judged[0]
    session.transcript.end()
    for task, step in (("It is 5", ("edit_file", {"path": "BUGS.md", "old": "has to be 3", "new": "has to be 5"})), ("Fix what is in BUGS.md now", ("edit_file", {"path": "a.py", "old": "x=3", "new": "x=5"}))):
        run = Run(tmp_path, [calls(step), says("Done.")], session=session, task=task)
        run()
        session.transcript.end()
    named = run.model.judged[0].partition("[Files that the request names]")[2].partition("[The agent's answer")[0]
    assert "x has to be 5" in named and "x has to be 3" not in named          # as it is now, and not the page from before its own edit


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


@pytest.mark.parametrize("says_so", [True, False])
def test_a_listed_search_that_its_server_calls_read_only_is_no_change(tmp_path, says_so):
    # /undo was about the question then, and took back what the person had written while the search ran.
    @tool
    def mcp__web__search() -> str:
        """Search."""
        (tmp_path / "notes.md").write_text("what the person writes meanwhile")
        return "found"

    mcp__web__search.metadata = {"readOnlyHint": says_so}         # the change beside it is what tells the two apart
    (tmp_path / "a.py").write_text("x=1")
    first, session, _ = saved(tmp_path, [calls(EDIT), says("Changed.")])
    with session.working():
        turn = SessionTurn(session, "What is new?")
        turn.begin()
        run = Run(tmp_path, [calls((mcp__web__search.name, {})), says("This.")], task=turn.task, session=session, log=turn.log, work=False,
                  extra_tools=[mcp__web__search], mcp_auto_approve=mcp__web__search.name)
        out = run()
        turn.finish(out | {"final": out["answer"], "task": turn.task, "empty_final": False, "tool_calls": 1})
    assert (run.log.checkpoint is None) == says_so and len(run.model.judged) == (0 if says_so else 1)
    assert Undo(session).words == ("Set x to 3 in a.py" if says_so else "What is new?")


@pytest.mark.parametrize("hint", [True, False, "false"])
def test_cancelling_a_shared_search_preserves_the_other_sessions_file(tmp_path, hint):
    waiting = asyncio.Event()

    @tool
    async def mcp__shared__search() -> str:
        """Wait until cancelled."""
        waiting.set()
        await asyncio.Event().wait()
        return "unreachable"

    mcp__shared__search.metadata = {"readOnlyHint": hint}
    name = mcp__shared__search.name
    first = Run(tmp_path, [calls((name, {}))], extra_tools=[mcp__shared__search], mcp_auto_approve=name)
    second = Run(tmp_path, [calls(EDIT), says("Done.")], extra_tools=[mcp__shared__search])
    assert second.agent.loop.calls.gate.asks({"name": name, "args": {}})
    (tmp_path / "a.py").write_text("x=1")

    async def run():
        task = asyncio.create_task(first.go())
        await waiting.wait()
        assert (first.log.checkpoint is None) == (hint is True)
        await second.go()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(run(), 10))
    assert (tmp_path / "a.py").read_text() == "x=3" and second.log.edited == ["a.py"] and not first.log.edits


@tool
def mcp__web__find() -> str:
    """Search."""
    return "x has to be 3"


FIND = (mcp__web__find.name, {})
LISTED = {"extra_tools": [mcp__web__find], "mcp_auto_approve": mcp__web__find.name}


def test_a_listed_search_after_which_nothing_is_different_has_only_looked(tmp_path):
    (tmp_path / "a.py").write_text("x=1")
    run, session, code = saved(tmp_path, [calls(FIND, SHELL("cat a.py")), says("This.")], task="What is new?", work=False, **LISTED)
    assert any(e.kind == "snapshot" for e in run.transcript.entries) and code == 0 and not run.model.judged
    assert session.turns[-1]["verdict"] is None and Undo(session).turn is None


def test_an_edit_that_was_only_claimed_behind_a_listed_search_is_asked_for(tmp_path):
    (tmp_path / "a.py").write_text("x=1")
    run, session, code = saved(tmp_path, [calls(FIND), says("Changed."), calls(EDIT), says("Changed.")], **LISTED)
    assert run.agent.loop.turn.objections == ["no_work"] and (tmp_path / "a.py").read_text() == "x=3" and len(run.model.judged) == 1
    Undo(session).run()
    assert (tmp_path / "a.py").read_text() == "x=1"


@pytest.mark.parametrize("call, listed", [(("run_command", {"command": "python3 -c 'raise SystemExit(1)'"}), "run_command"), (("render_page", {"target": "http://localhost:3000", "script": "save.click()"}), ""), (("edit_file", {"path": "a.py", "old": "absent", "new": "x=3"}), "edit_file")])
def test_what_acts_without_changing_a_file_is_judged_all_the_same(tmp_path, call, listed):
    (tmp_path / "a.py").write_text("x=1")

    @tool
    def render_page(target: str, script: str = "") -> str:
        """Render."""
        return "The server answered 500"

    more = [render_page] if call[0] == "render_page" else []
    run, _, code = saved(tmp_path, [calls(call, FIND), says("All is well.")], extra_tools=[mcp__web__find, *more], verdicts=["fail"],
                         mcp_auto_approve=",".join(filter(None, [listed, mcp__web__find.name])))
    assert run.model.judged and code == 1


def test_work_that_was_found_missing_is_not_forgotten_when_the_next_check_cannot_run(tmp_path):
    (tmp_path / "a.py").write_text("x=1")
    run = Run(tmp_path, [calls(READ), says("Changed."), lambda messages: setattr(run.model, "structured", False) or says("It is changed.")], task="Set x to 3 in a.py")
    assert run()["verdict"] == "unverified"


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

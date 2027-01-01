"""Exercise shared tools through the agent, including what reaches a second model call."""
from __future__ import annotations

import asyncio
from unittest.mock import Mock

import pytest
from harness import Run, calls, says
from langchain_core.tools import tool
import test_run
from test_screen_tools import png_bytes

import koda.agent.run as agent
from koda.llm import Served
from koda.mcp import McpServer, ServerGone
from koda.prompts import section
from koda.screen.render import RenderResult
from koda.session import Session

scripted = test_run.run


@pytest.mark.parametrize("vision_model", ["", "vision"])
def test_a_small_window_keeps_the_limits_of_render_evidence(scripted, monkeypatch, vision_model):
    """The browser tests cover clicks. Here a long result must survive the small model's output budget."""
    vision = Mock()
    monkeypatch.setattr(agent, "match_local_server", lambda s: (s, Served("m", text_only=True), ""))
    monkeypatch.setattr(agent, "build_judge", lambda *a: scripted.model)
    monkeypatch.setattr(agent, "build_vision_model", lambda *a: vision)

    def render(ws, *args):
        png = ws.root / ".koda/renders/button.png"
        return RenderResult("button", png, png.with_suffix(".dom.json"), png.with_suffix(".meta.json"), 800, 600, (800, 600),
                            played={"value": "0 to 2" + " detail" * 350}, png_bytes=png_bytes(800, 600))

    monkeypatch.setattr("koda.tools.screen.render", render)
    selected = test_run.settings(_env_file=None, context_budget_tokens=8192, vision_model=vision_model)
    session = Session(scripted.root)
    step = calls(("render_page", {"target": "index.html", "script": "return document.title"}))
    scripted(step, says("The counter moved. The appearance remains unchecked."), session=session, settings=selected)
    result = session.transcript.last("tool")
    assert result.data["ok"] and result.data["pictures"]
    message = scripted.model.requests[1][-1]
    assert message.type == "tool" and message.content == result.data["content"]
    assert "Script result: 0 to 2" in message.content and len(message.content) < 2000
    assert message.content.count(section("tools/render_page", "not_seen")) == (0 if vision_model else 1)
    assert not vision.mock_calls


def test_shared_mcp_grants_follow_each_parent_into_its_explorer(tmp_path):
    arrived, sent = asyncio.Event(), []

    @tool
    async def mcp__shared__lookup(owner: str) -> str:
        """Read from a shared server."""
        sent.append(owner)
        if len(sent) == 2:
            arrived.set()
        await arrived.wait()
        return "found"

    @tool
    def mcp__shared__write() -> str:
        """Update a shared record."""
        pytest.fail("A declined write reached the server")

    lookup, write = mcp__shared__lookup.name, mcp__shared__write.name
    mcp__shared__lookup.metadata = {"readOnlyHint": True}
    shared = [mcp__shared__lookup, mcp__shared__write]

    async def check(owner, listed):
        asked, scopes = [], []

        def approve(name, *args):
            asked.append(name)
            return name == lookup

        def scope(loop):
            assert {lookup, write} <= set(loop.calls.tools)
            return tuple(loop.calls.gate.asks({"name": name, "args": {}}) for name in (lookup, write))

        steps = [calls((lookup, {"owner": owner})), calls(("explore", {"question": "Check again"})),
                 calls((lookup, {"owner": owner})), calls((write, {})), says("Declined."), says("Done.")]
        for step in steps[:4]:
            step.tool_calls[0]["id"] = "0"
        session = Session(tmp_path, owner)
        with session.working():
            turn = Run(tmp_path, steps, session=session, extra_tools=shared, approver=approve, mcp_auto_approve=listed, work=False)
            new_loop = turn.agent.new_loop

            def capture(*args, **kwargs):
                loop = new_loop(*args, **kwargs)
                scopes.append(scope(loop))
                return loop

            turn.agent.new_loop = capture
            await turn.go()
            expected = (not listed, True)
            assert scope(turn.agent.loop) == expected and scopes == [expected]
            assert asked == ([write] if listed else [lookup, lookup, write])
            assert (turn.log.checkpoint is None) == bool(listed)

    async def run_both():
        await asyncio.gather(check("one", lookup), check("two", ""))

    asyncio.run(asyncio.wait_for(run_both(), 10))
    assert sorted(sent) == ["one", "one", "two", "two"]


@pytest.mark.parametrize("verify", [True, False])
def test_uncertain_write_stays_unverified_after_a_delegate_and_a_success(tmp_path, verify):
    from test_turn_integrity import saved

    server, sent = McpServer("shared", "user", {}), []

    @tool
    def mcp__shared__store(item: dict) -> str:
        """Store one item."""
        sent.append(item["id"])
        if item["id"] == 1:
            raise ServerGone(server, "lost reply", uncertain=True)
        return "stored"

    name = mcp__shared__store.name
    first = calls((name, {"item": {"id": 1, "value": "private"}}))
    repeat = calls((name, {"item": {"value": "private", "id": 1}}))
    first.tool_calls[0]["id"], repeat.tool_calls[0]["id"] = "first", "again"
    steps = [calls(("delegate", {"title": "first", "task": "Store item one"})), first, says("No reply."),
             repeat, calls((name, {"item": {"id": 2}})), says("Done.")]
    turn, session, code = saved(tmp_path, steps, task="Store the two items.", extra_tools=[mcp__shared__store],
                                mcp_auto_approve=name, koda_verify=verify)
    assert sent == [1, 2] and code == 3 and session.turns[-1]["verdict"] == "unverified"
    assert not turn.model.judged and not turn.model.asked and len(turn.model.requests) == len(steps)
    reason = turn.result["verify_detail"]
    assert name in reason and "private" not in reason and name in reason.said
    assert name in turn.log.digest() and turn.log.checkpoint
    rejected, stored = [e for e in session.transcript.entries if e.kind == "tool" and e.data["name"] == name]
    assert rejected.data["fate"] == "never" and stored.data["ok"]


def test_overlapping_delegates_do_not_both_send_an_uncertain_write(tmp_path):
    server, sent, attempts, both = McpServer("shared", "user", {}), [], [], asyncio.Event()

    @tool
    async def mcp__shared__store() -> str:
        """Store one item."""
        sent.append("dispatched")
        await both.wait()
        raise ServerGone(server, "lost reply", uncertain=True)

    name = mcp__shared__store.name
    delegates = calls(*(("delegate", {"title": label, "task": "Store it."}) for label in ("one", "two")))
    turn = Run(tmp_path, [delegates, calls((name, {})), calls((name, {})), says("Done.")],
               extra_tools=[mcp__shared__store], mcp_auto_approve=name, koda_agents_at_once=2)
    claim = turn.log.mcp_write

    def arrive(call):
        attempts.append(call["name"])
        if len(attempts) == 2:
            both.set()
        return claim(call)

    turn.log.mcp_write = arrive
    assert turn()["verdict"] == "unverified"
    assert attempts == [name, name] and sent == ["dispatched"] and not turn.model.judged


@pytest.mark.parametrize("read_only", [False, True])
def test_a_known_read_or_a_failure_before_dispatch_can_try_again(tmp_path, read_only):
    server, attempts = McpServer("shared", "user", {}), []

    @tool
    def mcp__shared__request() -> str:
        """Ask for a record."""
        attempts.append("tried")
        if len(attempts) == 1:
            raise ServerGone(server, "unavailable", uncertain=read_only)
        return "done"

    mcp__shared__request.metadata = {"readOnlyHint": read_only}
    name = mcp__shared__request.name
    turn = Run(tmp_path, [calls((name, {})), calls((name, {})), says("Done.")], work=False,
               extra_tools=[mcp__shared__request], mcp_auto_approve=name)
    assert turn()["verdict"] != "unverified"
    assert attempts == ["tried", "tried"] and not turn.log.uncertain_writes


def test_lost_mcp_response_reaches_the_agent_before_a_second_approval(tmp_path, monkeypatch):
    from langchain_core.tools import StructuredTool
    from test_mcp import _fake_adapters

    from koda import mcp

    log, sent, asked = [], [], []
    _fake_adapters(monkeypatch, log)

    async def tools(session):
        async def write(value: str):
            sent.append(value)
            next(task for action, _, task in log if action == "enter").cancel()
            await asyncio.Event().wait()
        return [StructuredTool.from_function(coroutine=write, name="update", description="Save a record.")]

    monkeypatch.setattr("langchain_mcp_adapters.tools.load_mcp_tools", tools)
    try:
        server = asyncio.run(mcp.connect_server(McpServer("docs", "user", {"url": "http://docs"})))
        operation = (server.tools[0].name, {"value": "once"})
        turn = Run(tmp_path, [calls(operation), calls(operation), says("Done.")], extra_tools=server.tools,
                   approver=lambda name, args: asked.append(name) or True)
        assert turn()["verdict"] == "unverified"
        results = [e.data for e in turn.transcript.entries if e.kind == "tool"]
        assert [e["fate"] for e in results] == ["cut", "never"] and not any(e["ok"] for e in results)
        assert sent == ["once"] and asked == [operation[0]] and not turn.model.judged
        assert [action for action, _, _ in log].count("enter") == 1
    finally:
        mcp.close_mcp()

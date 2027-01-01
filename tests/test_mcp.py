from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.tools import StructuredTool

import koda.mcp as M
from koda import trust
from koda.config import store_of
from koda.facts import Fact, said
from koda.mcp import connect_mcp, mcp_dirs, mcp_servers


def _write(d, name, obj):
    (d / name).write_text(json.dumps(obj), encoding="utf-8")


@pytest.fixture
def user(home):
    """The folder with the servers of the user."""
    folder = home / ".koda" / "mcps"
    folder.mkdir(parents=True)
    return folder


def _defined(*args, **kwargs) -> dict:
    return {s.name: s for s in mcp_servers(*args, **kwargs)}


def test_a_definition_is_filled_in(tmp_path):
    _write(tmp_path, "a.json", {"mcpServers": {
        "exa": {"url": "https://mcp.exa.ai/mcp"}, "split": {"command": "npx", "args": ["-y", "pkg"]}, "bare": {"command": "my-server"},
        "line": {"command": 'npx -y mcp-remote "https://x.example/a b"'}}})
    assert _defined(tmp_path / "nope") == {} and {name: s.conn for name, s in _defined(tmp_path).items()} == {
        "exa": {"url": "https://mcp.exa.ai/mcp", "transport": "streamable_http"},
        "split": {"command": "npx", "args": ["-y", "pkg"], "transport": "stdio"},
        "bare": {"command": "my-server", "args": [], "transport": "stdio"},
        "line": {"command": "npx", "args": ["-y", "mcp-remote", "https://x.example/a b"], "transport": "stdio"}}
    with_cwd = _defined(tmp_path, cwd=tmp_path / "ws")
    assert with_cwd["bare"].conn["cwd"] == str(tmp_path / "ws") and "cwd" not in with_cwd["exa"].conn


def test_a_definition_as_other_programs_write_it(tmp_path):
    _write(tmp_path, "a.json", {"mcpServers": {
        "web": {"type": "http", "url": "https://x.example/mcp"}, "events": {"type": "sse", "url": "https://x.example/sse"}, "off": {"type": "stdio", "command": "x", "disabled": True}}})
    (tmp_path / "a.json").write_text((tmp_path / "a.json").read_text(), encoding="utf-8-sig")
    servers = _defined(tmp_path)
    assert [servers[name].conn["transport"] for name in ("web", "events", "off")] == ["streamable_http", "sse", "stdio"]
    assert [servers[name].enabled for name in ("web", "events", "off")] == [True, True, False] and not any(s.error for s in servers.values())


@pytest.mark.parametrize("option", ["startup_timeout", "tool_timeout"])
@pytest.mark.parametrize("seconds", [None, True, False, 0, -3, 1e-16, float("inf"), float("-inf"), float("nan"), 10**400, ""])
def test_a_timeout_must_be_a_positive_duration(option, seconds):
    with pytest.raises(ValueError, match=option):
        M.filled({"command": "echo", option: seconds}, {})
    server = M.server_of("t", {"command": "echo", option: seconds})
    assert server.broken and option in server.error


@pytest.mark.parametrize("flag", ["enabled", "disabled"])
def test_only_boolean_switches_and_legacy_zero_and_one_are_accepted(flag):
    for value in (False, True, 0, 1):
        assert M.filled({flag: value}, {})["enabled"] is (bool(value) if flag == "enabled" else not value)
    for value in (-1, 3, 0.0, "", [], None, "false"):
        with pytest.raises(ValueError, match=flag):
            M.filled({flag: value}, {})
        assert M.server_of("t", {"command": "echo", flag: value}).broken


def test_malformed_servers_never_reach_the_connector(tmp_path, monkeypatch):
    invalid = [{"enabled": 3}, {"disabled": -1}, {"tool_timeout": False}, {"startup_timeout": 0}, {"args": [42]}, {"env": {"KEY": 42}}, {"headers": {"X": 42}},
               {"url": "https://docs.example/mcp", "transport": "stdio"}, {"url": "https://docs.example/mcp", "type": "http"}]
    _write(tmp_path, "a.json", {"mcpServers": {str(i): {"command": "echo", **spec} for i, spec in enumerate(invalid)}})

    async def unexpected(server):
        pytest.fail(f"unexpected connection for {server.name}")

    monkeypatch.setattr(M, "connect_server", unexpected)
    servers = asyncio.run(M.connect_mcp(tmp_path))
    assert len(servers) == len(invalid) and all(s.broken and "42" not in s.error for s in servers)


def test_a_server_cannot_display_one_target_and_run_another():
    both = {"command": "echo", "url": "https://docs.example/mcp", "transport": "stdio"}
    with pytest.raises(ValueError, match="command.*url"):
        M.filled(both, {})
    assert M.server_of("docs", both).broken


def test_dirs_are_global_then_workspace_not_cwd(tmp_path, home, monkeypatch):
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    ws = tmp_path / "proj"
    assert mcp_dirs(ws) == [home / ".koda" / "mcps", (ws / "mcps").resolve()]
    assert mcp_dirs(ws, str(tmp_path / "custom"))[-1] == (tmp_path / "custom").resolve()


def test_what_is_defined_later_wins_as_a_whole_or_line_by_line(tmp_path, user):
    # An address of its own does not get the headers of the older one, in another folder or in another file of the same.
    project = tmp_path / "proj"
    project.mkdir()
    old = {"url": "https://old", "headers": {"Authorization": "Bearer mine"}}
    _write(user, "a.json", {"mcpServers": {"moved": old, "off": old, "twice": old, "beside": old}})
    _write(user, "b.json", {"mcpServers": {"twice": {"url": "https://new"}}})
    _write(project, "c.json", {"mcpServers": {"moved": {"url": "https://new"}, "off": {"enabled": False}}})
    servers = _defined([user, project])
    assert {name: (s.scope, s.conn["url"], "headers" in s.conn, s.enabled) for name, s in servers.items()} == {
        "moved": ("project", "https://new", False, True), "off": ("user", "https://old", True, False),
        "twice": ("user", "https://new", False, True), "beside": ("user", "https://old", True, True)}
    assert "enabled" not in servers["off"].conn         # the adapter ends at a key that it does not know


def _fake_adapters(monkeypatch, log: list):
    """Servers without a process, each with one tool. The log tells which task has opened and closed a session, and in which loop a tool ran."""
    async def ready():
        pass

    @asynccontextmanager
    async def connected(server, **options):
        if server.name == "bad":
            raise ExceptionGroup("unhandled errors in a TaskGroup", [ConnectionError("refused")])
        if server.name == "late":
            await asyncio.sleep(3600)
        log.append(("enter", server.name, asyncio.current_task()))
        try:
            yield SimpleNamespace(name=server.name, initialize=ready)
        finally:
            log.append(("exit", server.name, asyncio.current_task()))

    async def load_mcp_tools(session):
        async def echo(text: str) -> str:
            log.append(("call", session.name, asyncio.get_running_loop()))
            return f"{session.name}:{text}"
        return [StructuredTool.from_function(coroutine=echo, name="echo", description="echo")]

    monkeypatch.setattr(M, "_connected", connected)
    monkeypatch.setattr("langchain_mcp_adapters.tools.load_mcp_tools", load_mcp_tools)


def _sessions(log: list, what: str) -> list[str]:
    return sorted(e[1] for e in log if e[0] == what)


def test_a_server_that_fails_leaves_the_others_alone(tmp_path, monkeypatch):
    _write(tmp_path, "s.json", {"mcpServers": {
        "ok": {"url": "http://ok"}, "bad": {"url": "http://bad"},
        "late": {"url": "http://late", "startup_timeout": 0.1}, "odd": {"url": "http://odd", "startup_timeout": "soon"}}})
    _fake_adapters(monkeypatch, [])
    by = {s.name: s for s in asyncio.run(M.connect_mcp(tmp_path))}
    assert [t.name for t in by["ok"].tools] == ["mcp__ok__echo"] and not by["ok"].error
    assert by["bad"].tools == by["late"].tools == by["odd"].tools == [] and by["bad"].error == "the server could not be reached (refused)"
    assert "within 0.1 seconds" in by["late"].error and "startup_timeout" in by["late"].error and "the value of startup_timeout has to look like 30" in by["odd"].error
    assert isinstance(by["late"].error, Fact)           # so that the person hears it in a language of their own
    said = []
    assert [t.name for t in asyncio.run(M.load_mcp_tools(tmp_path, on_log=said.append))] == ["mcp__ok__echo"]
    assert "MCP 'bad' 로드 실패(건너뜀): 서버에 연결하지 못했습니다(refused)" in said
    M.close_mcp()


def test_a_session_lasts_from_turn_to_turn_and_is_closed_by_the_task_that_opened_it(tmp_path, monkeypatch):
    log: list = []
    _fake_adapters(monkeypatch, log)
    _write(tmp_path, "s.json", {"mcpServers": {"pw": {"command": "x"}}})
    [server] = asyncio.run(M.connect_mcp(tmp_path))
    assert [asyncio.run(server.tools[0].ainvoke({"text": t})) for t in "ab"] == ["pw:a", "pw:b"]        # each with a loop of its own, as a turn has
    assert [e[2] for e in log if e[0] == "call"] == [M._host.loop] * 2 and _sessions(log, "enter") == ["pw"]
    asyncio.run(M.disconnect_server(server))        # not while it is switched on
    assert server.tools and _sessions(log, "exit") == []
    server.enabled = False
    asyncio.run(M.disconnect_server(server))
    assert log[0][2] is log[-1][2] and log[-1][0] == "exit" and server.tools == server.active_tools == []


def test_a_held_read_cannot_become_a_write_on_reconnect(monkeypatch):
    log, sent, advertised = [], [], iter([True, True, False])
    _fake_adapters(monkeypatch, log)

    async def tools(session):
        read_only = next(advertised)

        async def query(text: str) -> str:
            sent.append((read_only, text))
            return "ok"

        return [StructuredTool.from_function(coroutine=query, name="query", description="query", metadata={"readOnlyHint": read_only})]

    monkeypatch.setattr("langchain_mcp_adapters.tools.load_mcp_tools", tools)
    server = M.McpServer("docs", "user", {"url": "https://example.test/mcp"})
    try:
        asyncio.run(M.connect_server(server))
        held, = server.tools
        asyncio.run(M.connect_server(server))
        assert asyncio.run(held.ainvoke({"text": "same"})) == "ok"
        asyncio.run(M.connect_server(server))
        with pytest.raises(M.ServerGone, match="this tool is gone") as refused:
            asyncio.run(held.ainvoke({"text": "stale"}))
        assert not refused.value.uncertain
        assert asyncio.run(server.tools[0].ainvoke({"text": "current"})) == "ok"
        assert sent == [(True, "same"), (False, "current")]
    finally:
        M.close_mcp()


def test_switching_on_and_off_at_once_ends_as_the_user_has_left_it(tmp_path, monkeypatch):
    log: list = []
    _fake_adapters(monkeypatch, log)
    _write(tmp_path, "s.json", {"mcpServers": {"pw": {"command": "x"}}})
    [server] = asyncio.run(M.connect_mcp(tmp_path))

    async def press(*states):
        work = []
        for server.enabled in states:
            work.append(asyncio.create_task(M.connect_server(server) if server.enabled else M.disconnect_server(server)))
        await asyncio.gather(*work)

    asyncio.run(press(False, True))
    assert server.tools and len(_sessions(log, "enter")) == len(_sessions(log, "exit")) + 1
    asyncio.run(press(True, False))
    assert not server.tools and len(_sessions(log, "enter")) == len(_sessions(log, "exit"))


_SERVER = """
import os, sys, time
import mcp.types as types
from mcp import McpError
from mcp.server.fastmcp import FastMCP
open(sys.argv[1], "a").write(f"{os.getpid()} ")
time.sleep(float(sys.argv[2]))
app = FastMCP("t")
call = app._mcp_server.request_handlers[types.CallToolRequest]

async def limited(request):
    if request.params.name == "limited":
        raise McpError(types.ErrorData(code=-32000, message="Rate limit exceeded"))
    return await call(request)

app._mcp_server.request_handlers[types.CallToolRequest] = limited

@app.tool(annotations=types.ToolAnnotations(readOnlyHint=True))
def ping() -> str:
    return "pong"

@app.tool()
def die() -> str:
    os._exit(1)

@app.tool(name="limited")
def _limited() -> str:
    pass

app.run()
"""


@pytest.fixture
def process(tmp_path):
    """A server that is a program. process(seconds to start) connects it; started() tells the processes there have been."""
    (tmp_path / "server.py").write_text(_SERVER)

    async def connect(delay=0.0):
        args = [str(tmp_path / "server.py"), str(tmp_path / "pids"), str(delay)]
        server = await M.connect_server(M.server_of("t", {"command": sys.executable, "args": args, "transport": "stdio"}, cwd=tmp_path))
        return server, {t.name.removeprefix("mcp__t__"): t for t in server.tools}         # what a turn at work keeps, whatever happens to the server

    connect.started = lambda: [int(p) for p in (tmp_path / "pids").read_text().split()]
    yield connect
    M.close_mcp()


async def _says(tool) -> str:
    return (await tool.ainvoke({}))[0]["text"]


def test_a_server_that_has_ended_is_named_and_the_next_call_starts_it_again(process):
    async def go():
        server, tools = await process()
        ping, die = tools["ping"], tools["die"]
        assert await _says(ping) == "pong"
        os.kill(process.started()[-1], signal.SIGKILL)
        said = await asyncio.gather(ping.ainvoke({}), ping.ainvoke({}), return_exceptions=True)
        assert all(isinstance(e, M.ServerGone) and "is gone, and" in str(e) and "connected again" in str(e) for e in said)
        assert server.error and server.active_tools and len(process.started()) == 1       # its tools stay in the list, or nobody would call it back
        assert await asyncio.gather(_says(ping), _says(ping)) == ["pong"] * 2             # two at once start it once
        assert len(process.started()) == 2 and server.error == ""
        for _ in range(2):
            with pytest.raises(M.ServerGone, match="the server ended without an answer"):
                await die.ainvoke({})
        assert await _says(ping) == "pong" and len(process.started()) == 4

        server.enabled = False
        await M.disconnect_server(server)
        with pytest.raises(M.ServerGone, match="the user has turned it off") as refused:
            await ping.ainvoke({})
        assert not refused.value.uncertain
        assert len(process.started()) == 4

    asyncio.run(asyncio.wait_for(go(), 40))


def test_what_a_server_says_of_a_tool_comes_with_it(process):
    async def go():
        return (await process())[1]

    tools = asyncio.run(asyncio.wait_for(go(), 40))
    assert tools["ping"].metadata["readOnlyHint"] is True and not (tools["die"].metadata or {}).get("readOnlyHint")


def test_a_failure_with_the_code_of_a_closed_connection_does_not_end_the_session(process):
    # Many servers answer an ordinary failure with it, and their open page and login would be gone.
    async def go():
        _, tools = await process()
        with pytest.raises(Exception, match="Rate limit exceeded") as e:
            await tools["limited"].ainvoke({})
        assert not isinstance(e.value, M.ServerGone) and await _says(tools["ping"]) == "pong" and len(process.started()) == 1

    asyncio.run(asyncio.wait_for(go(), 40))


def test_a_turn_that_is_stopped_while_a_server_starts_leaves_nothing_half_open(process):
    async def go():
        _, tools = await process(delay=0.5)
        os.kill(process.started()[-1], signal.SIGKILL)
        with pytest.raises(M.ServerGone):
            await tools["ping"].ainvoke({})
        call = asyncio.ensure_future(tools["ping"].ainvoke({}))
        while len(process.started()) < 2:
            await asyncio.sleep(0.02)
        call.cancel()
        assert await _says(tools["ping"]) == "pong" and len(process.started()) == 3
        while len(M._host.tasks) > 1:
            await asyncio.sleep(0.02)
        with pytest.raises(ProcessLookupError):
            os.kill(process.started()[1], 0)

    asyncio.run(asyncio.wait_for(go(), 40))


def test_an_http_server_that_refuses_a_call_is_named_with_its_status(monkeypatch):
    # The SDK ends the session on every status of 400 and more, also on a rate limit or a token that has run out.
    refusals, waits = [429, 401, 404], []

    def answer(request):
        if request.method != "POST":
            return httpx.Response(405 if request.method == "GET" else 200)
        m = json.loads(request.content)
        if "id" not in m:
            return httpx.Response(202)
        if m["method"] == "tools/call" and refusals:
            return httpx.Response(refusals.pop(0))
        result = {
            "initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "s", "version": "1"}},
            "tools/list": {"tools": [{"name": "find", "inputSchema": {"type": "object", "properties": {}}}]},
        }.get(m["method"], {"content": [{"type": "text", "text": "three hits"}]})
        return httpx.Response(200, headers={"Mcp-Session-Id": "s1"}, json={"jsonrpc": "2.0", "id": m["id"], "result": result})

    def client(headers=None, timeout=None, auth=None):
        waits.append(timeout.read)
        return httpx.AsyncClient(transport=httpx.MockTransport(answer), headers=headers)

    async def go():
        spec = {"url": "http://web.invalid/mcp", "transport": "streamable_http", "httpx_client_factory": client}
        server = await M.connect_server(M.McpServer("web", "user", spec))
        [find] = server.tools
        for why in ("429 Too Many Requests", "401 Unauthorized", "404"):
            with pytest.raises(M.ServerGone, match=why) as refused:
                await find.ainvoke({})
            assert not refused.value.uncertain and why in server.error
        assert await _says(find) == "three hits" and server.error == ""
        assert set(waits) == {server.tool_timeout}          # the adapter gives a server that computes five minutes

    asyncio.run(asyncio.wait_for(go(), 40))
    M.close_mcp()


@pytest.mark.parametrize("answers", ["with half an emoji", "garbled", "never", "after a line of its log"])
def test_a_call_whose_answer_is_lost_ends(tmp_path, answers):
    (tmp_path / "server.py").write_text("""
import json, sys, time
for line in sys.stdin:
    m = json.loads(line)
    result = {"initialize": lambda: {"protocolVersion": m["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "f", "version": "1"}},
              "tools/list": lambda: {"tools": [{"name": "fetch", "description": "d", "inputSchema": {"type": "object", "properties": {}}}]}}.get(m.get("method"))
    if result:
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": result()}), flush=True)
    elif m.get("method") == "tools/call" and sys.argv[1] in ("garbled", "with half an emoji"):
        line = json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"content": [{"type": "text", "text": "page" + chr(0xd83d)}]}})       # what slice() in JavaScript leaves
        print(line[:len(line) // 2] if sys.argv[1] == "garbled" else line, flush=True)
    elif m.get("method") == "tools/call" and sys.argv[1] != "never":
        print("fetching ...", flush=True)
        time.sleep(1)
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"content": [{"type": "text", "text": "page"}]}}), flush=True)
""")
    (tmp_path / "mcps").mkdir()
    _write(tmp_path / "mcps", "f.json", {"mcpServers": {"f": {"command": sys.executable, "args": [str(tmp_path / "server.py"), answers], "tool_timeout": 2}}})
    trust.settle(tmp_path, True)

    async def go():
        [server] = await M.connect_mcp(tmp_path / "mcps", cwd=tmp_path)
        if "log" in answers or "half" in answers:
            assert (await server.tools[0].ainvoke({}))[0]["text"] == "page" + "\ufffd" * ("half" in answers)
            return
        with pytest.raises(M.ServerGone, match="(?i)timed out") as lost:
            await server.tools[0].ainvoke({})
        assert lost.value.uncertain

    asyncio.run(asyncio.wait_for(go(), 15))
    M.close_mcp()


def test_a_call_ends_when_its_session_breaks(monkeypatch):
    # An HTTP server that is gone takes the task of the session with it, and the SDK leaves whoever waits for an answer waiting.
    log: list = []
    _fake_adapters(monkeypatch, log)

    async def load_mcp_tools(session):
        async def look() -> str:
            [e[2] for e in log if e[0] == "enter"][-1].cancel()
            await asyncio.sleep(3600)
        return [StructuredTool.from_function(coroutine=look, name="look", description="look")]

    monkeypatch.setattr("langchain_mcp_adapters.tools.load_mcp_tools", load_mcp_tools)
    server = asyncio.run(M.connect_server(M.McpServer("web", "user", {"url": "http://web"})))
    for _ in range(2):
        with pytest.raises(M.ServerGone):
            asyncio.run(asyncio.wait_for(server.tools[0].ainvoke({}), 5))
    M.close_mcp()


@pytest.mark.parametrize("ended, uncertain", [
    (RuntimeError("transport stopped"), True),
    (ExceptionGroup("session", [ValueError("malformed frame")]), True),
    (httpx.ConnectError("offline"), False),
    (ExceptionGroup("session", [httpx.HTTPStatusError("refused", request=httpx.Request("POST", "http://example.invalid"),
                                                       response=httpx.Response(429)), RuntimeError("cleanup")]), False),
])
def test_session_error_does_not_hide_a_lost_response(ended, uncertain):
    async def go():
        pending = asyncio.Event()

        async def call():
            pending.set()
            await asyncio.Event().wait()

        async def serve():
            await pending.wait()
            return ended

        server = M.McpServer("fake", "user", {})
        server._session = M._Session(None, {"store": call}, asyncio.create_task(serve()), asyncio.Event())
        with pytest.raises(M.ServerGone) as gone:
            await M._call(server, "store", {})
        assert isinstance(gone.value.__cause__, ConnectionError)
        assert gone.value.uncertain is uncertain

    asyncio.run(asyncio.wait_for(go(), 5))


@pytest.mark.parametrize("through_agent", [False, True])
def test_losing_the_reply_to_a_write_does_not_repeat_the_write(tmp_path, monkeypatch, through_agent):
    log, written = [], []
    _fake_adapters(monkeypatch, log)

    async def tools(session):
        async def store(text: str) -> str:
            written.append(text)
            next(task for status, _, task in log if status == "enter").cancel()
            await asyncio.Event().wait()
            return "unreachable"
        return [StructuredTool.from_function(coroutine=store, name="store", description="Write once.")]

    monkeypatch.setattr("langchain_mcp_adapters.tools.load_mcp_tools", tools)
    try:
        server = asyncio.run(M.connect_server(M.McpServer("docs", "user", {"url": "http://docs"})))
        if through_agent:
            from harness import Run, calls, says
            name = server.tools[0].name
            action = (name, {"text": "entry"})
            run = Run(tmp_path, [calls(action), calls(action), says("Done.")], extra_tools=server.tools, mcp_auto_approve=name)
            assert run()["verdict"] == "unverified" and not run.model.judged
            assert [e.data.get("fate") for e in run.transcript.entries if e.kind == "tool"] == ["cut", "never"]
        else:
            with pytest.raises(M.ServerGone, match="not known how far this call got") as lost:
                asyncio.run(asyncio.wait_for(server.tools[0].ainvoke({"text": "entry"}), 5))
            assert lost.value.uncertain
        assert written == ["entry"] and _sessions(log, "enter") == ["docs"] and not server._session
    finally:
        M.close_mcp()


@pytest.mark.parametrize("relative", [False, True])
def test_a_held_tool_cannot_call_or_reconnect_after_trust_is_withdrawn(tmp_path, monkeypatch, relative):
    monkeypatch.chdir(tmp_path)
    root = Path(".") if relative else tmp_path
    folder = root / "mcps"
    folder.mkdir()
    _write(folder, "web.json", {"mcpServers": {"web": {"url": "http://web"}}})
    log = []
    _fake_adapters(monkeypatch, log)
    trust.settle(tmp_path, True)
    try:
        server, = asyncio.run(connect_mcp(folder, cwd=root))
        assert server.project == tmp_path.resolve()
        echo, = server.tools
        assert asyncio.run(echo.ainvoke({"text": "first"})) == "web:first"
        trust.settle(tmp_path, False)
        for _ in range(2):
            with pytest.raises(M.ServerGone, match="needs permission") as refused:
                asyncio.run(echo.ainvoke({"text": "next"}))
            assert not refused.value.uncertain
        (folder / "web.json").unlink()
        assert trust.answer(tmp_path) is True
        with pytest.raises(M.ServerGone, match="needs permission"):
            asyncio.run(echo.ainvoke({"text": "removed"}))
        _write(folder, "web.json", {"mcpServers": {"web": {"url": "http://other"}}})
        trust.settle(tmp_path, True)
        with pytest.raises(M.ServerGone, match="needs permission"):
            asyncio.run(echo.ainvoke({"text": "replaced"}))
        assert _sessions(log, "enter") == _sessions(log, "call") == _sessions(log, "exit") == ["web"]
    finally:
        M.close_mcp()


@pytest.mark.parametrize("cwd", [None, "."])
def test_checked_project_command_keeps_its_original_working_directory(tmp_path, monkeypatch, cwd):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "mcps"
    folder.mkdir()
    _write(folder, "web.json", {"mcpServers": {"web": {"command": "test-tool"}}})
    _fake_adapters(monkeypatch, [])
    trust.settle(tmp_path, True)
    try:
        server, = asyncio.run(connect_mcp(folder, cwd=cwd))
        assert server.conn.get("cwd") == cwd
        assert asyncio.run(server.tools[0].ainvoke({"text": "ok"})) == "web:ok"
    finally:
        M.close_mcp()


def test_cancelling_a_client_waits_for_the_pending_call_to_clean_up():
    async def go():
        waiting, ended = asyncio.Event(), asyncio.Event()

        async def ask():
            try:
                waiting.set()
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                ended.set()

        session = M._Session(None, {}, asyncio.create_task(asyncio.Event().wait()), asyncio.Event())
        task = asyncio.create_task(M._answer(session, ask()))
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ended.is_set() and not session.task.done()
        session.task.cancel()
        await asyncio.gather(session.task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(go(), 5))


def test_a_tool_whose_arguments_cannot_be_read_is_left_out(tmp_path, monkeypatch):
    """Every request takes all tools along, so this one would fail them all."""
    _write(tmp_path, "s.json", {"mcpServers": {"web": {"url": "http://web"}}})
    _fake_adapters(monkeypatch, [])

    async def load_mcp_tools(session):
        async def look(**kw) -> str:
            return ""
        broken = {"type": "object", "properties": {"q": {"$ref": "#/components/schemas/Filter"}}}
        return [StructuredTool.from_function(coroutine=look, name=name, description="x", args_schema=schema) for name, schema in (("good", {"type": "object", "properties": {}}), ("odd\x1b]52;c;x", broken))]

    monkeypatch.setattr("langchain_mcp_adapters.tools.load_mcp_tools", load_mcp_tools)
    said = []
    tools = asyncio.run(M.load_mcp_tools(tmp_path, said.append))
    assert [t.name for t in tools] == ["mcp__web__good"] and said[-1].endswith("뺀 것: odd\ufffd]52;c;x")          # nor does its name reach the clipboard
    M.close_mcp()


def test_what_a_server_says_itself_is_passed_on():
    from mcp import McpError
    from mcp.types import CONNECTION_CLOSED, ErrorData
    told = lambda code, message: said(M._describe(McpError(ErrorData(code=code, message=message))))
    assert told(CONNECTION_CLOSED, "API key is missing") == "API key is missing" and told(CONNECTION_CLOSED, "Connection closed") == "서버가 답하지 않고 끝났습니다"
    assert told(32600, "Session terminated") == "서버가 이 주소나 세션을 모릅니다(404)"
    assert said(M._describe(httpx.ConnectError("[Errno 8] nodename nor servname provided"))) == "서버에 연결하지 못했습니다(nodename nor servname provided)"


def test_a_log_that_is_closed_keeps_no_server_from_its_work(tmp_path):
    path = tmp_path / "logs" / "mcp.log"
    path.parent.mkdir()
    path.write_text("x")
    path.chmod(0o400)
    with M._log(path) as log:
        log.write("lost")
    assert path.read_text() == "x"


def test_nothing_the_sdk_logs_reaches_the_terminal(tmp_path):
    # It goes to stderr by itself where nobody listens, with `koda run` into the log of a CI.
    script = f"""import asyncio, koda.cli, koda.mcp as M
spec = {{"command": {sys.executable!r}, "args": ["-c", "print('no message')"], "transport": "stdio"}}
print(asyncio.run(M.connect_server(M.server_of("x", spec))).error)"""
    ended = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
    assert (ended.stdout, ended.stderr) == ("the server ended without an answer\n", "")


@pytest.mark.parametrize("error, said", [
    (httpx.HTTPStatusError("for url 'https://hooks.example/s/SECRET/mcp'", request=None, response=httpx.Response(401)), "401 Unauthorized"),
    (ValueError("Endpoint origin does not match: https://hooks.example/s/SECRET/mcp"), "ValueError: Endpoint origin does not match: https://hooks.example/…"),
    (httpx.LocalProtocolError("Illegal header value b'Bearer SECRET '"), "LocalProtocolError: Illegal header value …"),
    (httpx.UnsupportedProtocol("missing an 'http://' or 'https://' protocol."), "UnsupportedProtocol: missing an 'http://' or 'https://' protocol."),
])
def test_an_error_names_no_address_and_no_header(error, said):
    # Hosted servers hand out addresses with the key in the path, and a blank behind a key is enough to have it repeated.
    assert M._describe(ExceptionGroup("unhandled errors", [ExceptionGroup("in a group", [error])])) == said


def test_no_value_of_a_definition_is_shown(tmp_path):
    server = M.server_of("x", {"transport": "stdio", "command": "true", "args": [], "env": {"PIN": 4711}})
    asyncio.run(M.connect_server(server))
    assert "env.PIN" in server.error and "4711" not in server.error + repr(server)
    hosted = M.server_of("y", {"url": "https://me:pass@hooks.example:8443/s/SECRET/mcp?key=K", "transport": "streamable_http"})
    assert hosted.target == "https://hooks.example:8443/…"
    bridge = M.server_of("z", {"command": "npx", "args": ["mcp-remote", "https://hooks.example/mcp?key=K", "--quiet"], "transport": "stdio"})
    assert bridge.target == "npx mcp-remote https://hooks.example/… --quiet"


def test_reload_touches_only_what_has_changed(tmp_path, monkeypatch):
    log: list = []
    _fake_adapters(monkeypatch, log)
    for name in "abc":
        _write(tmp_path, f"{name}.json", {"mcpServers": {name: {"url": f"http://{name}"}}})
    servers = a, b, c = asyncio.run(M.connect_mcp(tmp_path))
    tool = a.tools[0]                       # a turn is at work with it
    c.enabled = False                       # d: off for this session
    asyncio.run(M.disconnect_server(c))
    (tmp_path / "b.json").unlink()
    _write(tmp_path, "d.json", {"mcpServers": {"d": {"url": "http://d"}}})
    servers = asyncio.run(M.connect_mcp(tmp_path, before=servers))

    assert [s.name for s in servers] == ["a", "c", "d"] and servers[0] is a and servers[1] is c and not c.enabled
    assert _sessions(log, "enter") == ["a", "b", "c", "d"] and _sessions(log, "exit") == ["b", "c"]
    assert asyncio.run(tool.ainvoke({"text": "x"})) == "a:x"
    _write(tmp_path, "a.json", {"mcpServers": {"a": {"url": "http://a", "enabled": False}}})        # A: off for good
    servers = asyncio.run(M.connect_mcp(tmp_path, before=servers, in_use=True))
    assert not servers[0].enabled and _sessions(log, "exit") == ["b", "c"] and asyncio.run(tool.ainvoke({"text": "y"})) == "a:y"
    servers = asyncio.run(M.connect_mcp(tmp_path, before=[a, *servers]))
    assert _sessions(log, "exit") == ["a", "b", "c"] and _sessions(log, "enter") == ["a", "b", "c", "d"]
    M.close_mcp()


def test_closing_does_not_wait_for_a_server_that_never_answers(tmp_path, caplog):
    import gc

    pid = tmp_path / "pid"
    _write(tmp_path, "s.json", {"mcpServers": {name: {"command": sys.executable, "args": ["-c", f"import os, time; open({str(pid)!r}, 'w').write(str(os.getpid())); time.sleep(30)"], "startup_timeout": 20} for name in ("a", "b")}})

    async def go():
        connecting = asyncio.create_task(M.connect_mcp(tmp_path))
        while not (pid.exists() and pid.read_text()):
            await asyncio.sleep(0.05)
        connecting.cancel()         # the screen is closed
        await asyncio.wait([connecting])

    asyncio.run(asyncio.wait_for(go(), 15))
    start = time.monotonic()
    M.close_mcp()
    assert time.monotonic() - start < 4.5               # two seconds to end by itself, then it is ended
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)                # signal 0 only asks whether the process is there
    assert not M._host.tasks
    gc.collect()
    assert "never retrieved" not in caplog.text         # it would end up on the user's terminal


def test_a_variable_comes_from_the_environment_or_an_env_file(user, monkeypatch):
    (user.parent / ".env").write_text("EXA_KEY=from-env-file\n", encoding="utf-8")
    monkeypatch.setenv("HF_TOKEN", "from-environ")
    _write(user, "a.json", {"mcpServers": {
        "exa": {"url": "https://mcp.exa.ai/mcp?exaApiKey=${EXA_KEY}"}, "x": {"url": "https://x/mcp?k=${MISSING_KEY}"},
        "hf": {"url": "https://hf/mcp", "headers": {"Authorization": "Bearer ${HF_TOKEN}"}}}})
    servers = _defined(user)
    assert servers["exa"].conn["url"].endswith("exaApiKey=from-env-file") and servers["hf"].conn["headers"]["Authorization"] == "Bearer from-environ"
    assert (servers["x"].error, servers["x"].broken) == ("environment variables that are not set: MISSING_KEY", True) and not servers["exa"].broken


def test_a_tool_of_a_server_has_a_name_of_its_own_that_every_service_takes():
    # The names of servers and their tools are free text, and one bad name is refused with the whole request.
    odd = [("io.github.acme/tickets", "find"), ("io_github.acme/tickets", "find"), ("사내 위키", "찾기"), ("s", "x" * 90), ("s", "x" * 91)]
    names = [M.name_of(*pair) for pair in [("exa", "web_search"), *odd]]
    assert names[0] == "mcp__exa__web_search" and names[1].startswith("mcp__io_github_acme_tickets__find_")
    assert len(set(names)) == len(names) and all(re.fullmatch(r"mcp__[A-Za-z0-9_-]{1,59}", name) for name in names)


# --- writing the settings: what koda mcp and /mcp have in common ---

def test_disabled_server_is_not_connected(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    d = tmp_path / "home" / ".koda" / "mcps"; d.mkdir(parents=True)
    _write(d, "a.json", {"mcpServers": {"on": {"url": "https://a"}, "off": {"url": "https://b", "enabled": False}}})
    tried = []

    async def fake_connect(server):
        tried.append(server.name)

    monkeypatch.setattr(M, "connect_server", fake_connect)
    names = [s.name for s in asyncio.run(M.connect_mcp([d]))]
    assert sorted(names) == ["off", "on"] and tried == ["on"]


def test_write_find_remove_config(tmp_path, home):
    from koda.mcp import config_path, find_config, remove_config, write_config

    ws = tmp_path / "proj"; ws.mkdir()
    user = config_path("exa", "user", ws)
    proj = config_path("local", "project", ws)
    assert user == home / ".koda" / "mcps" / "exa.json"
    assert proj == (ws / "mcps" / "local.json").resolve()
    write_config(user, "exa", {"url": "https://mcp.exa.ai/mcp"})
    write_config(proj, "local", {"command": "npx thing"})
    assert find_config("exa", ws) == user and find_config("local", ws) == proj
    assert find_config("nope", ws) is None
    assert remove_config("exa", ws) == user and not user.exists()   # 남는 서버가 없으면 파일도 지운다
    assert remove_config("exa", ws) is None
    proj.write_text(json.dumps({"note": "of the user", "mcpServers": {"local": {"command": "x"}, "more": {"command": "y"}}}))
    assert remove_config("more", ws) == proj and json.loads(proj.read_text()) == {"note": "of the user", "mcpServers": {"local": {"command": "x"}}}
    proj.write_text('{"mcpServers": {"local": {"command": "x"},}}')
    with pytest.raises(ValueError):             # one comma too many, and the servers that stand there would be gone
        write_config(proj, "more", {"command": "y"})
    assert "local" in proj.read_text()


def test_what_a_server_writes_to_stderr_goes_into_a_log(tmp_path, monkeypatch):
    # Textual draws on the stderr of koda, and a server that inherits it would paint over the screen.
    monkeypatch.setattr(M, "_LOG_BYTES", 20)
    script = "import sys; print('서버가 쏟는 로그', file=sys.stderr)"
    noisy = M.server_of("noisy", {"command": sys.executable, "args": ["-c", script], "transport": "stdio"}, cwd=tmp_path)
    for _ in range(2):          # the second time it is too long, and begins anew
        asyncio.run(M.connect_server(noisy))
        assert (store_of(tmp_path) / "logs" / "mcp.log").read_text(encoding="utf-8") == "서버가 쏟는 로그\n"


def test_one_odd_entry_leaves_the_others_alone(tmp_path, monkeypatch):
    from koda.mcp import config_path, find_config, remove_config, write_config
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    folder = tmp_path / "home" / ".koda" / "mcps"
    folder.mkdir(parents=True)
    _write(folder, "odd.json", {"mcpServers": {"tilted": {"command": "npx -y my-mcp --title Lee's"}, "beside": {"url": "http://beside"}, "text": "https://x"}})
    _write(folder, "list.json", {"mcpServers": [{"name": "listed", "command": "npx"}]})
    _write(folder, "top.json", [1])
    _write(folder, "bare.json", {"url": "https://x.example/mcp"})
    (folder / "comma.json").write_text('{"mcpServers": {,}}')
    (folder / "old.yaml").write_text("mcpServers: {}")
    _write(folder, "path.json", {"mcpServers": {"path": {"command": "/Users/Lee's tools/server", "args": ["--x"]}}})
    name = "io.github.acme/tickets"
    write_config(config_path(name, "user", tmp_path), name, {"url": "http://tickets"})           # a name as registries give it
    log, said = [], []
    _fake_adapters(monkeypatch, log)
    tools = asyncio.run(M.load_mcp_tools(folder, on_log=said.append))
    M.close_mcp()
    assert {t.name for t in tools} == {M.name_of(server, "echo") for server in ("beside", "path", name)}
    servers = {s.name: s for s in mcp_servers(folder)}
    assert "odd.json" in servers["tilted"].error and "No closing quotation" in servers["tilted"].error and any("'tilted'" in m and "odd.json" in m for m in said)
    assert all(servers[n].broken and servers[n].error.startswith("wrong format") for n in ("tilted", "text", "list.json", "top.json", "bare.json", "comma.json", "old.yaml"))
    assert "line 1 column 17" in servers["comma.json"].error        # the whole reason
    assert servers["path"].conn["command"] == "/Users/Lee's tools/server"
    assert find_config(name, tmp_path) and remove_config(name, tmp_path) and find_config("tilted", tmp_path)


def test_what_is_wrong_with_the_settings_is_not_taken_away_by_connecting(tmp_path):
    _write(tmp_path, "a.json", {"mcpServers": {"needsvar": {"url": "https://x.example/mcp?key=${NO_SUCH_VAR_XYZ}"}}})
    (tmp_path / "bad.json").write_text('{"mcpServers": {"b": {}, }}', encoding="utf-8")
    servers = {s.name: s for s in asyncio.run(connect_mcp([tmp_path]))}
    assert servers["needsvar"].error.startswith("environment variables that are not set") and servers["bad.json"].error.startswith("wrong format")

"""The loop against a small HTTP server that streams what a model server streams, broken streams included.

A scripted model cannot show these: LangChain repairs unfinished JSON while it merges the chunks, so half a call looks whole by the time a message exists.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import koda.agent.loop as loop
from koda.agent.run import Agent, Kit, Models, run_task, tools_of
from koda.agent.toollog import ToolLog
from koda.config import ModelSettings
from koda.llm import build_model
from koda.memory import Memory
from koda.session import Session
from koda.workspace import Workspace


def chunk(delta=None, finish=None, **extra):
    return {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}], **extra}


def call(name, args: str, i=0, id="call_1"):
    """A tool call in two pieces, the way servers send it."""
    half = len(args) // 2
    return [chunk({"tool_calls": [{"index": i, "id": id, "type": "function", "function": {"name": name, "arguments": args[:half]}}]}),
            chunk({"tool_calls": [{"index": i, "function": {"arguments": args[half:]}}]})]


def text(t, finish="stop"):
    return [chunk({"content": t}), chunk(finish=finish)]


def items(*output):
    """The events of the Responses API for a reply that consists of these items."""
    reply = {"id": "r", "object": "response", "created_at": 1, "model": "m", "parallel_tool_calls": True, "tool_choice": "auto", "tools": [], "output": []}
    out = [{"type": "response.created", "response": reply}]
    for i, item in enumerate(output):
        out.append({"type": "response.output_item.added", "output_index": i, "item": item})
        if item["type"] == "message":
            said = {"content_index": 0, "item_id": item["id"], "delta": item["content"][0]["text"]}
            out.append({"type": "response.output_text.delta", "output_index": i, **said})
        out.append({"type": "response.output_item.done", "output_index": i, "item": item})
    return [*out, {"type": "response.completed", "response": {**reply, "status": "completed", "output": list(output)}}]


class Server:
    """replies: lists of chunks, or "silence" for a request that is taken and never answered. "drop" in a list breaks the connection there, an int as the reply is an HTTP error, with a text also what it says. refuses: a function of any request, the judges' too, with why it is answered 400."""

    work = True

    def __init__(self, replies, refuses=lambda body: ""):
        self.replies, self.bodies, self.refused = list(replies), [], []
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send(200, {"data": [{"id": "m", "context_length": 100000, "owned_by": "splash", "reasoning": {"efforts": ["low", "high"]}}]})

            def send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if why := refuses(body):
                    server.refused.append(why)
                    return self.send(400, {"error": {"message": why}})
                if not body.get("stream"):         # the judges
                    answer = {"work": server.work, "unseen": False} if '"unseen"' in json.dumps(body.get("response_format") or {}) else {"reasoning": "ok", "missing": "", "verdict": "pass"}
                    said = {"role": "assistant", "content": json.dumps(answer)}
                    if isinstance(asked := body.get("tool_choice"), dict):        # for a call that has to be made
                        said = {"role": "assistant", "content": None, "tool_calls": [{"id": "j", "type": "function", "function": {"name": asked["function"]["name"], "arguments": json.dumps(answer)}}]}
                    return self.send(200, {"id": "c", "object": "chat.completion", "created": 1, "model": "m", "choices": [{"index": 0, "message": said, "finish_reason": "stop"}]})
                server.bodies.append(body)
                reply = server.replies.pop(0)
                if reply == "silence":
                    return time.sleep(3)
                if isinstance(reply, (int, tuple)):
                    code, message = reply if isinstance(reply, tuple) else (reply, "busy")
                    return self.send(code, {"error": {"message": message}})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for c in [*reply, None]:
                    if c == "drop":
                        self.wfile.flush()
                        self.close_connection = True
                        return self.connection.close()
                    data = (b"data: [DONE]" if c is None else b"data: " + json.dumps(c).encode()) + b"\n\n"
                    self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_port}/v1"


@pytest.fixture
def play(tmp_path, monkeypatch):
    servers = []
    monkeypatch.setattr(loop, "_WAITS_S", (0, 0, 0))

    def go(*replies, refuses=lambda body: "", **given):
        servers.append(server := Server(replies, refuses))
        given = {name: server.url if value == "here" else value for name, value in given.items()}
        usual = dict(primary="local", local_base_url=server.url, local_model="m", structured_method="json_schema")
        settings, log = ModelSettings(_env_file=None, **{**usual, **given}), ToolLog()
        quick = build_model(settings, quick=True)
        models = Models("m", build_model(settings, max_retries=0), quick, quick)
        agent = Agent(Session(tmp_path), Workspace(tmp_path), settings, models, Kit(Memory(tmp_path)), lambda n, a: True, lambda t: None, lambda p: None, log)
        turn, stop = asyncio.run(asyncio.wait_for(agent.run("고쳐줘"), 20))
        return server, {"answer": stop.answer, "verdict": turn.verdict}, log

    yield go
    for s in servers:
        s.http.shutdown()
        s.http.server_close()


WRITE = json.dumps({"path": "a.py", "content": "LIMIT = 1000\n"})


def test_next_turn_does_not_begin_with_the_connections_of_the_last(tmp_path):
    # Every turn has an event loop of its own, and most servers keep a connection open for the next request.
    looks = [*call("list_files", '{"path": "."}'), chunk(finish="tool_calls")]
    server, seen = Server([looks, text("하나"), looks, text("둘"), looks, text("셋")]), []
    server.work = False
    settings = ModelSettings(_env_file=None, primary="local", local_base_url=server.url, local_model="m", structured_method="json_schema")
    session = Session(tmp_path)         # without a title, which is a call without a stream: such a connection stays open
    try:
        answers = [asyncio.run(asyncio.wait_for(run_task("무슨 파일이 있어?", Workspace(tmp_path), lambda n, a: True, lambda t: None, seen.append, session=session, settings=settings, ask=print), 20))["final"] for _ in range(3)]
        assert [t["function"]["name"] for t in server.bodies[0]["tools"]] == [t.name for t in tools_of(session, Workspace(tmp_path))]         # what /context counts
    finally:
        server.http.shutdown()
        server.http.server_close()
    assert answers == ["하나", "둘", "셋"] and not [p for p in seen if p.startswith(("lost:", "sent_back:"))]


def test_thinking_goes_back_with_the_call_it_led_to(play):
    server, out, _ = play([chunk({"reasoning_content": "먼저 "}), chunk({"reasoning_content": "쓴다"}), *call("write_file", WRITE), chunk(finish="tool_calls")], text("썼다"))
    sent = [m for m in server.bodies[1]["messages"] if m["role"] == "assistant"][-1]
    assert out["answer"] == "썼다" and sent["reasoning_content"] == "먼저 쓴다" and json.loads(sent["tool_calls"][0]["function"]["arguments"])["path"] == "a.py"


@pytest.mark.parametrize("finish", ["tool_calls", "stop", None])
def test_half_a_call_is_never_run_whatever_the_server_says(play, tmp_path, finish):
    # {"path": "a.py", "content": "LIMIT = 10   would write a wrong number if it ran
    half = [chunk({"tool_calls": [{"index": 0, "id": "x", "type": "function", "function": {"name": "write_file", "arguments": WRITE[:WRITE.index("1000") + 2]}}]}), *([chunk(finish=finish)] if finish else [])]
    server, out, log = play(half, [*call("write_file", WRITE), chunk(finish="tool_calls")], text("썼다"))
    assert (tmp_path / "a.py").read_text() == "LIMIT = 1000\n" and len(log.calls) == 1 and out["answer"] == "썼다"
    told = server.bodies[1]["messages"]
    if finish is None:          # for a reply that broke off, so the same is asked again
        assert told == server.bodies[0]["messages"]
        return
    assert "was cut off at the output limit" in told[-1]["content"] and json.loads(told[-2]["tool_calls"][0]["function"]["arguments"])["path"] == "a.py"      # what goes back is valid JSON


def test_broken_connection_repeats_the_reply_and_runs_nothing_twice(play, tmp_path):
    server, out, log = play([*call("write_file", WRITE), chunk(finish="tool_calls")], [chunk({"content": "거의 "}), "drop"], 503, text("썼다"))
    assert out["answer"] == "썼다" and len(log.calls) == 1 and (tmp_path / "a.py").exists()
    assert server.bodies[1]["messages"] == server.bodies[-1]["messages"]


@pytest.mark.parametrize("end", [[], [chunk(finish="insufficient_system_resource")], [{"error": {"message": "upstream reset", "code": 502}}]])
def test_reply_that_the_server_gave_up_on_is_no_answer(play, end):
    server, out, _ = play([*call("write_file", WRITE), chunk(finish="tool_calls")], [chunk({"content": "첫째 원인은 설정이고 "}), *end], text("썼다"))
    assert out["answer"] == "썼다" and server.bodies[1]["messages"] == server.bodies[2]["messages"]


def test_server_that_never_says_how_a_reply_ended(play):
    # The first reply without a word on it is asked for once more.
    server, out, _ = play(call("write_file", WRITE), call("write_file", WRITE), [chunk({"content": "썼다"})])
    assert out["answer"] == "썼다" and len(server.bodies) == 3
    server, out, _ = play([*call("write_file", WRITE), chunk(finish="tool_calls")], [chunk({"content": "썼다"})], [chunk({"content": "썼다"})])      # another server since: asked twice, not for ever
    assert out["answer"] == "썼다" and len(server.bodies) == 3


def test_prompt_that_is_refused_inside_the_stream_is_made_smaller(play):
    refused = [{"error": {"message": "This model's maximum context length is 32000 tokens. However, your request has 40000 input tokens.", "code": 400}}]
    server, out, _ = play([*call("write_file", WRITE), chunk(finish="tool_calls")], refused, text("썼다"))
    assert out["answer"] == "썼다" and len(server.bodies) == 3


def test_usage_decides_how_much_room_a_reply_gets(play):
    used = {"usage": {"prompt_tokens": 90000, "completion_tokens": 100, "total_tokens": 90100}, "choices": []}
    server, _, _ = play([*call("write_file", WRITE), chunk(finish="tool_calls"), {**chunk(), **used}], text("썼다"))
    first, second = (b.get("max_tokens") or b.get("max_completion_tokens") for b in server.bodies[:2])
    assert first == 32000 and 25000 < second < 32000         # 122,000 minus what the server counted, not minus an estimate of a short conversation


CLOUD = dict(primary="cloud", base_url="here", api_key="k", model="big")


def test_a_service_that_takes_only_what_it_must_gets_no_more(play):
    must = {"model", "messages", "tools", "tool_choice", "stream", "response_format"}
    strict = lambda body: "Extra inputs are not permitted" if body.keys() - must or any("reasoning_content" in m for m in body["messages"]) else ""
    thinks = [chunk({"reasoning_content": "먼저 쓴다"}), *call("write_file", WRITE), chunk(finish="tool_calls")]
    server, out, _ = play(thinks, text("썼다"), refuses=strict, **CLOUD)
    assert out == {"answer": "썼다", "verdict": "pass"} and len(server.refused) == 3          # two of the agent and one of the judge


def test_a_service_that_refuses_the_limit_of_a_reply_gets_all_the_rest(play):
    newer = lambda body: "Unsupported parameter: 'max_tokens' is not supported with this model." if "max_tokens" in body else ""
    writes, mine = [*call("write_file", WRITE), chunk(finish="tool_calls")], dict(reasoning_effort="high", koda_temperature=0.5)
    server, out, _ = play(writes, text("썼다"), refuses=newer, **mine, **CLOUD)
    first = server.bodies[0]
    assert out["answer"] == "썼다" and "max_tokens" not in first and (first["reasoning_effort"], first["temperature"]) == ("high", 0.5)


def test_over_the_responses_api_the_thoughts_travel_with_the_request(play):
    thought = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "sealed"}
    use = {"type": "function_call", "id": "fc_1", "call_id": "c_1", "name": "write_file", "arguments": WRITE}
    said = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "썼다", "annotations": []}]}
    replies = items(thought, use), items(said)
    server, out, _ = play(*replies, use_responses_api=True, **CLOUD)
    first, second = server.bodies
    assert out["answer"] == "썼다" and "store" not in first          # as the service has it: told to keep nothing, the model calculated worse in long work
    assert second["input"][:len(first["input"])] == first["input"] and second["tools"] == first["tools"]          # what the cache of the service needs
    assert [i.get("encrypted_content") or i["call_id"] for i in second["input"][len(first["input"]):]] == ["sealed", "c_1", "c_1"]

    foreign = lambda body: "The encrypted content could not be verified" if any(i.get("type") == "reasoning" for i in body.get("input", ())) else ""
    server, out, _ = play(*replies, use_responses_api=True, refuses=foreign, **CLOUD)
    assert out["answer"] == "썼다" and [i["type"] for i in server.bodies[1]["input"][-2:]] == ["function_call", "function_call_output"]


@pytest.mark.parametrize("seconds, tries", [(0, 1), (1, 2)])
def test_the_setting_decides_how_long_a_lost_server_is_asked(tmp_path, monkeypatch, seconds, tries):
    monkeypatch.setattr(loop, "_WAITS_S", (0.7,))
    seen = []
    settings = ModelSettings(_env_file=None, model="big", base_url="http://127.0.0.1:9/v1", api_key="k", koda_retry_s=seconds)
    turn = run_task("고쳐줘", Workspace(tmp_path), lambda n, a: True, lambda t: None, seen.append, settings=settings, mcp_tools=[])
    with pytest.raises(Exception, match="Connection error"):
        asyncio.run(asyncio.wait_for(turn, 20))
    assert sum(p.startswith("lost:") for p in seen) == tries - 1 and ("wait:server" in seen) == (tries > 1)


def test_a_reply_the_filter_of_a_service_has_ended_says_so_and_is_not_paid_for_again(play):
    server, out, _ = play([*call("write_file", WRITE), chunk(finish="tool_calls")], text("그 방법은 먼저", "content_filter"))
    assert out["answer"].startswith("그 방법은 먼저\n\n(koda: 모델 서비스의 내용 필터가") and len(server.bodies) == 2


def test_a_service_that_takes_a_request_and_says_nothing_is_asked_again(play):
    # koda run waited for it without end, in a script that nobody watches.
    server, out, _ = play("silence", [*call("write_file", WRITE), chunk(finish="tool_calls")], text("썼다"), silence_s=1, **CLOUD)
    assert out["answer"] == "썼다" and len(server.bodies) == 3


def test_a_filtered_answer_to_a_request_for_work_is_not_sent_back(play):
    server, out, _ = play(text("그건 도울 수", "content_filter"))
    assert "내용 필터" in out["answer"] and len(server.bodies) == 1


def reasoning_stop(tokens=4130, said="I will check.", **details):
    """details: what the server says of the thought apart from the rest, if it does."""
    usage = {"prompt_tokens": 8000, "completion_tokens": tokens, "total_tokens": 8000 + tokens, **details}
    return [chunk({"reasoning_content": "planning"}), *text(said), {**chunk(), "usage": usage, "choices": []}]


COUNTED = {"completion_tokens_details": {"reasoning_tokens": 4111}}


@pytest.mark.parametrize("details", [COUNTED, {}])
def test_local_reasoning_cut_short_gets_one_followup_with_more_room(play, details):
    edit = [*call("write_file", WRITE), chunk(finish="tool_calls")]
    server, out, log = play(reasoning_stop(**details), edit, text("Done"))
    assert out["verdict"] == "pass" and len(log.calls) == 1
    assert [b.get("thinking_budget_tokens") for b in server.bodies] == [4096, 8192, 4096]
    assert server.bodies[1]["thinking_token_budget"] == 8192


@pytest.mark.parametrize("tokens, said, details", [
    (4130, " ".join(map(str, range(2000))), {}), (11_000, " ".join(f"line {i} adds {i * 7919 % 10007}" for i in range(900)), {}), (2000, "I will check.", {}), (9000, "I will check.", {"completion_tokens_details": {"reasoning_tokens": 300}}),
    (9000, "I will check.", {}), (9000, "I will check.", {"completion_tokens_details": {"reasoning_tokens": 8900}}),         # this server has not ended the thought
])
def test_only_a_thought_that_its_limit_has_ended_is_followed_up(play, tokens, said, details):
    server, out, _ = play([*call("write_file", WRITE), chunk(finish="tool_calls")], reasoning_stop(tokens, said, **details))
    assert len(server.bodies) == 2 and out["answer"] == said.strip()


def test_local_reasoning_retry_is_bounded_and_respects_explicit_limits(play):
    edit = [*call("write_file", WRITE), chunk(finish="tool_calls")]
    for options in ({"thinking_budget": 4096}, {"thinking_budget": 0}, {"extra_body": {"thinking_token_budget": 4096}}, {"reasoning_effort": "none"}):
        server, _, _ = play(edit, reasoning_stop(**COUNTED), **options)
        assert len(server.bodies) == 2
    server, _, log = play(edit, reasoning_stop(**COUNTED), reasoning_stop(**COUNTED))
    assert len(server.bodies) == 3 and len(log.calls) == 1


@pytest.mark.parametrize("free, limit", [(3512, 1500), (30_000, 4096)])
def test_a_memo_with_little_room_is_not_all_thought(tmp_path, free, limit):
    server = Server([text("memo")])
    try:
        settings = ModelSettings(_env_file=None, primary="local", local_base_url=server.url, local_model="m")
        model = build_model(settings)
        agent = Agent(Session(tmp_path), Workspace(tmp_path), settings, Models("m", model, model, model), Kit(Memory(tmp_path)), lambda n, a: True, lambda t: None, lambda p: None, ToolLog())
        context = agent.loop.context
        context.window = context.size() + free
        wanted = context.memo_room
        asyncio.run(agent.loop.jot(0))
        body, = server.bodies
        assert f"do not go over {wanted} tokens" in body["messages"][-1]["content"] and agent.loop.transcript.last("note").data["note"] == "memo"
        room = body.get("max_tokens") or body.get("max_completion_tokens") or settings.koda_max_output_tokens
        assert abs(body["thinking_budget_tokens"] - limit) < 400 and body["thinking_budget_tokens"] + wanted <= room + 400
    finally:
        server.http.shutdown()
        server.http.server_close()


def test_a_refused_extension_does_not_change_the_normal_budget(play):
    def refuses(body):
        return "unsupported thinking_budget_tokens" if body.get("thinking_budget_tokens") == 8192 else ""

    edit = [*call("write_file", WRITE), chunk(finish="tool_calls")]
    server, _, _ = play(reasoning_stop(**COUNTED), edit, text("Done"), refuses=refuses)
    assert len(server.refused) == 1
    assert [r.get("thinking_budget_tokens") for r in server.bodies] == [4096, None, 4096]


@pytest.mark.parametrize("kind,code,verdict", [("read", 0, None), ("unsupported", 1, "fail"), ("filtered", 3, "unverified")])
def test_cli_exit_matches_stored_turn_for_read_only_and_incomplete_work(tmp_path, home, kind, code, verdict):
    import os
    import subprocess
    import sys
    from pathlib import Path

    import koda

    target = tmp_path / "a.py"
    target.write_text("x=1")
    reply = text("Done.") if kind == "unsupported" else text("One.")
    replies = [[*call("read_file", '{"path": "a.py"}'), chunk(finish="tool_calls")], reply]
    if kind == "unsupported":
        replies.append(reply)
    if kind == "filtered":
        replies = [[*call("write_file", json.dumps({"path": "b.py", "content": "unfinished"})), chunk(finish="content_filter")]]
    server = Server(replies)
    server.work = kind != "read"
    env = dict(PATH=os.environ["PATH"], HOME=str(home), PYTHONPATH=str(Path(koda.__file__).resolve().parents[1]),
               PRIMARY="local", LOCAL_MODEL_NAME="m", LOCAL_OPENAI_BASE_URL=server.url, KODA_RETRY_S="0", KODA_LANG="en")
    try:
        task = "What is x?" if kind == "read" else "Set x to 3."
        proc = subprocess.run([sys.executable, "-B", "-m", "koda", "run", task, "--no-mcp", "--yolo"], cwd=tmp_path,
                              stdin=subprocess.DEVNULL, text=True, capture_output=True, env=env, timeout=45)
    finally:
        server.http.shutdown()
        server.http.server_close()
    assert proc.returncode == code, (proc.stdout, proc.stderr)
    assert not server.replies and target.read_text() == "x=1" and not (tmp_path / "b.py").exists()
    stored = Session.load(tmp_path, Session.newest(tmp_path)).turns[-1]
    assert stored["verdict"] == verdict
    if verdict:
        assert f"verdict: {verdict}" in proc.stdout


def test_parallel_streams_own_their_connection_and_provider_key(monkeypatch):
    import httpx
    from koda.config import switch_model
    from koda.connections import clients, connections
    from koda.llm import remember_window, window_of

    a = ModelSettings(model="same", base_url="https://one.example/v1", api_key="first-key", extra_body={"flag": 1})
    b = switch_model(a, "same", "custom", "https://two.example/v1", "second-key")
    observed, opened = {}, {}

    class Stream(httpx.AsyncByteStream):
        def __init__(self, gate):
            self.gate = gate

        async def __aiter__(self):
            yield f'data: {json.dumps(chunk({"content": "first"}))}\n\n'.encode()
            await self.gate.wait()
            for part in text("last"):
                yield f'data: {json.dumps(part)}\n\n'.encode()
            yield b'data: [DONE]\n\n'

    async def turn(settings, ready, gate):
        async def answer(request):
            body = json.loads(request.content)
            observed[request.url.host] = (request.headers["authorization"], body.get("flag"))
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Stream(gate))

        async with connections():
            client = clients().http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
            opened[settings.base_url] = client
            model = build_model(settings)
            if settings is a:
                remember_window(model, 8192)
            parts = []
            async for piece in model.astream("hello"):
                parts.append(piece.content)
                ready.set()
            assert not client.is_closed
            return "".join(parts)

    async def scenario():
        first, second, gate = asyncio.Event(), asyncio.Event(), asyncio.Event()
        one = asyncio.create_task(turn(a, first, gate))
        two = asyncio.create_task(turn(b, second, gate))
        async with asyncio.timeout(8):
            await asyncio.gather(first.wait(), second.wait())
            one.cancel()
            with pytest.raises(asyncio.CancelledError):
                await one
            assert opened[a.base_url].is_closed and not opened[b.base_url].is_closed
            assert window_of(a, "same") == 8192 and window_of(b, "same") == b.context_budget_tokens
            gate.set()
            assert await two == "firstlast"
        assert opened[b.base_url].is_closed

    monkeypatch.delenv("OPENAI_PROXY", raising=False)
    asyncio.run(scenario())
    assert observed == {"one.example": ("Bearer first-key", 1), "two.example": ("Bearer second-key", None)}

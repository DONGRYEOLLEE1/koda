"""The loop against a small HTTP server that streams what a model server streams, broken streams included.

A scripted model cannot show these: LangChain repairs unfinished JSON while it merges the chunks, so half a call looks whole by the time a message exists.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from langchain_core.messages import AIMessage, ToolMessage

import koda.agent.loop as loop
from koda.agent.run import Agent, compact, run_task, tools_of
from koda.agent.toollog import ToolLog
from koda.agent.verify import _judge
from koda.config import ModelSettings
from koda.llm import _chat, _no_think, agent_model, build_model, reply_limit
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


class Server:
    """replies: lists of chunks, or "silence" for a request that is taken and never answered. "drop" in a list breaks the connection there, an int as the reply is an HTTP error, with a text also what it says. refuses: a function of any request, the judges' too, with why it is answered 400."""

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
                    answer = {"work": True, "unseen": False} if '"unseen"' in json.dumps(body.get("response_format") or {}) else {"reasoning": "ok", "missing": "", "verdict": "pass"}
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
        settings = ModelSettings(_env_file=None, **{**dict(primary="local", local_base_url=server.url, local_model="m", structured_method="json_schema", reasoning_style="effort"), **given})
        model, provider, _ = build_model(settings)
        fast, log = _no_think(model, settings), ToolLog()
        agent = Agent(agent_model(model, settings, provider, True, 2048, "splash"), fast, Workspace(tmp_path), lambda n, a: True, lambda t: None, lambda p: None, log=log)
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
    settings = ModelSettings(_env_file=None, primary="local", local_base_url=server.url, local_model="m", structured_method="json_schema", reasoning_style="effort")
    session = Session(tmp_path)         # without a title, which is a call without a stream: such a connection stays open
    try:
        answers = [asyncio.run(asyncio.wait_for(run_task("무슨 파일이 있어?", Workspace(tmp_path), lambda n, a: True, lambda t: None, seen.append, session=session, settings=settings), 20))["final"] for _ in range(3)]
        assert [t["function"]["name"] for t in server.bodies[0]["tools"]] == [t.name for t in tools_of(session, Workspace(tmp_path))]         # what /context counts
    finally:
        server.http.shutdown()
        server.http.server_close()
    assert answers == ["하나", "둘", "셋"] and not [p for p in seen if p.startswith("retry:")]


def test_thinking_goes_back_with_the_call_it_led_to(play):
    server, out, _ = play([chunk({"reasoning_content": "먼저 "}), chunk({"reasoning_content": "쓴다"}), *call("write_file", WRITE), chunk(finish="tool_calls")], text("썼다"))
    sent = [m for m in server.bodies[1]["messages"] if m["role"] == "assistant"][-1]
    assert out["answer"] == "썼다" and sent["reasoning_content"] == "먼저 쓴다" and json.loads(sent["tool_calls"][0]["function"]["arguments"])["path"] == "a.py"
    assert "temperature" not in server.bodies[0] and server.bodies[0]["thinking_token_budget"] == 2048


def test_effort_the_model_has_no_name_for_is_asked_for_by_another(play):
    server, out, _ = play((400, "Unexpected reasoning effort medium. Supported types are xhigh (default), high, and low."), [*call("write_file", WRITE), chunk(finish="tool_calls")], text("썼다"))
    assert out["answer"] == "썼다" and [b["reasoning_effort"] for b in server.bodies] == ["medium", "high", "high"]


def test_a_memo_the_server_refuses_for_its_effort_is_asked_for_again(tmp_path):
    session = Session(tmp_path)         # opened again: the memo of /compact is the first thing the server is asked for
    session.transcript.user("원인을 찾아줘")
    for i in range(8):
        session.transcript.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {"path": f"m{i}.py"}, "id": f"c{i}"}]))
        session.transcript.tool(ToolMessage("x = 1\n" * 900, tool_call_id=f"c{i}", name="read_file"))
    session.transcript.note("stopped", "멈췄다")
    server = Server([(400, "Unexpected reasoning effort low. Supported types are xhigh (default), and high."), text("알아낸 것: loader.py 412번째 줄")])
    settings = ModelSettings(_env_file=None, primary="local", local_base_url=server.url, local_model="m", structured_method="json_schema", reasoning_style="effort", reasoning_effort="low")
    try:
        asyncio.run(compact(session, Workspace(tmp_path), settings))
    finally:
        server.http.shutdown()
        server.http.server_close()
    assert [b["reasoning_effort"] for b in server.bodies] == ["low", "high"] and any("412번째 줄" in m.text for m in session.transcript.view())


def test_a_judge_asks_for_no_more_than_the_model_can_write():
    asked = []

    def refuses(body):
        asked.append(body.get("max_completion_tokens") or body.get("max_tokens"))
        return "max_tokens is too large: 12000. This model supports at most 4096 completion tokens, whereas you provided 12000." if asked[-1] > 4096 else ""

    server = Server([], refuses)
    try:
        verdict = asyncio.run(asyncio.wait_for(_judge(_chat("writes-little", server.url, "k", max_tokens=12_000), "판정해라"), 20))
    finally:
        server.http.shutdown()
        server.http.server_close()
    assert verdict == ("pass", "ok") and asked == [12_000, 4096]
    assert reply_limit(ModelSettings(_env_file=None), "writes-little") > 4096         # a service can allow the agent more, whose replies are streamed


@pytest.mark.parametrize("finish", ["tool_calls", "stop", None])
def test_half_a_call_is_never_run_whatever_the_server_says(play, tmp_path, finish):
    # {"path": "a.py", "content": "LIMIT = 10   would write a wrong number if it ran
    half = [chunk({"tool_calls": [{"index": 0, "id": "x", "type": "function", "function": {"name": "write_file", "arguments": WRITE[:WRITE.index("1000") + 2]}}]}), *([chunk(finish=finish)] if finish else [])]
    server, out, log = play(half, [*call("write_file", WRITE), chunk(finish="tool_calls")], text("썼다"))
    assert (tmp_path / "a.py").read_text() == "LIMIT = 1000\n" and len(log.calls) == 1 and out["answer"] == "썼다"
    told = server.bodies[1]["messages"]
    assert "잘려" in told[-1]["content"] and json.loads(told[-2]["tool_calls"][0]["function"]["arguments"])["path"] == "a.py"      # what goes back is valid JSON


def test_broken_connection_repeats_the_reply_and_runs_nothing_twice(play, tmp_path):
    server, out, log = play([*call("write_file", WRITE), chunk(finish="tool_calls")], [chunk({"content": "거의 "}), "drop"], 503, text("썼다"))
    assert out["answer"] == "썼다" and len(log.calls) == 1 and (tmp_path / "a.py").exists()
    assert server.bodies[1]["messages"] == server.bodies[-1]["messages"]


@pytest.mark.parametrize("end", [[], [chunk(finish="insufficient_system_resource")], [{"error": {"message": "upstream reset", "code": 502}}]])
def test_reply_that_the_server_gave_up_on_is_no_answer(play, end):
    server, out, _ = play([*call("write_file", WRITE), chunk(finish="tool_calls")], [chunk({"content": "첫째 원인은 설정이고 "}), *end], text("썼다"))
    assert out["answer"] == "썼다" and server.bodies[1]["messages"] == server.bodies[2]["messages"]


def test_server_that_never_says_how_a_reply_ended(play):
    server, out, _ = play([*call("write_file", WRITE)], [chunk({"content": "썼다"})])
    assert out["answer"] == "썼다" and len(server.bodies) == 2
    server, out, _ = play([*call("write_file", WRITE), chunk(finish="tool_calls")], [chunk({"content": "썼다"})], [chunk({"content": "썼다"})])      # another server since: asked twice, not for ever
    assert out["answer"] == "썼다" and len(server.bodies) == 3


def test_prompt_that_is_refused_inside_the_stream_is_made_smaller(play):
    refused = [{"error": {"message": "This model's maximum context length is 32768 tokens. However, your request has 40000 input tokens.", "code": 400}}]
    server, out, _ = play([*call("write_file", WRITE), chunk(finish="tool_calls")], refused, text("썼다"))
    assert out["answer"] == "썼다" and len(server.bodies) == 3


def test_usage_decides_how_much_room_a_reply_gets(play):
    used = {"usage": {"prompt_tokens": 100000, "completion_tokens": 100, "total_tokens": 100100}, "choices": []}
    server, _, _ = play([*call("write_file", WRITE), chunk(finish="tool_calls"), {**chunk(), **used}], text("썼다"))
    first, second = (b.get("max_tokens") or b.get("max_completion_tokens") for b in server.bodies[:2])
    assert first == 32768 and 17000 < second < 19000         # 122,000 minus what the server counted, not minus an estimate of a short conversation


CLOUD = dict(primary="openai", openai_base_url="here", openai_api_key="k", openai_model="big")


def test_what_a_service_does_not_take_is_left_out_of_every_request(play):
    # The newest models of OpenAI refuse a temperature, and Mistral every field it does not know. No setting helped, and the judges never learnt.
    def strict(body):
        for field, why in (("temperature", "Unsupported parameter: 'temperature' is not supported with this model."), ("stream_options", "[{'type': 'extra_forbidden', 'loc': ['body', 'stream_options'], 'msg': 'Extra inputs are not permitted'}]"),
                           ("max_completion_tokens", "Unrecognized request argument supplied: max_completion_tokens")):
            if field in body:
                return why
        return "Unsupported value: 'reasoning_effort' does not support 'none' with this model. Supported values are: 'low', 'medium', and 'high'." if body.get("reasoning_effort") == "none" else ""

    server, out, _ = play([*call("write_file", WRITE), chunk(finish="tool_calls")], text("썼다"), refuses=strict, **CLOUD)
    assert out == {"answer": "썼다", "verdict": "pass"} and len(server.refused) == 4        # each once
    assert all(b["max_tokens"] > 8000 and b["reasoning_effort"] == "medium" for b in server.bodies)          # nor was the refusal taken for a limit


def test_a_reply_the_filter_of_a_service_has_ended_says_so_and_is_not_paid_for_again(play):
    server, out, _ = play([*call("write_file", WRITE), chunk(finish="tool_calls")], text("그 방법은 먼저", "content_filter"))
    assert out["answer"].startswith("그 방법은 먼저\n\n(koda: 모델 서비스의 내용 필터가") and len(server.bodies) == 2


def test_a_service_that_takes_a_request_and_says_nothing_is_asked_again(play, monkeypatch):
    # koda run waited for it without end, in a script that nobody watches.
    import koda.llm as L
    monkeypatch.setattr(L, "_CLOUD", dataclasses.replace(L._CLOUD, silence_s=1.0))
    server, out, _ = play("silence", [*call("write_file", WRITE), chunk(finish="tool_calls")], text("썼다"), **CLOUD)
    assert out["answer"] == "썼다" and len(server.bodies) == 3


def test_a_filtered_answer_to_a_request_for_work_is_not_sent_back(play):
    server, out, _ = play(text("그건 도울 수", "content_filter"))
    assert "내용 필터" in out["answer"] and len(server.bodies) == 1


def test_a_limit_per_minute_is_a_window_that_the_conversation_is_made_to_fit(play):
    big = [*call("run_command", json.dumps({"command": "seq 1 9000"})), chunk(finish="tool_calls")]
    said = "Request too large for big on tokens per min (TPM): Limit 24000, Requested 45000. The input or output tokens must be reduced."
    server, out, _ = play(big, big, (429, said), text("끝"), **CLOUD)
    assert out["answer"] == "끝" and server.bodies[-1]["max_completion_tokens"] <= 24_000 and len(server.bodies) == 4

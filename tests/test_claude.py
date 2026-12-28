"""Claude over its own API: what koda sends, checked by the rules of the service, and what it makes of the stream that comes back."""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

import koda.agent.loop as loop
import koda.claude as claude
import koda.config as config
from koda.agent.run import Agent
from koda.agent.toollog import ToolLog
from koda.claude import ClaudeChat, to_claude
from koda.config import ModelSettings, switch_model
from koda.llm import _no_think, agent_model, build_model, coder_thinks
from koda.transcript import Transcript
from koda.workspace import Workspace


def test_a_conversation_in_the_words_of_the_service():
    gpt = AIMessage([{"type": "reasoning", "id": "rs_1", "encrypted_content": "x"}, {"type": "text", "text": "읽겠습니다.", "index": 1}], tool_calls=[{"name": "read_file", "args": {"path": "a.py"}, "id": "call_1"}])
    own = AIMessage([{"type": "thinking", "thinking": "", "signature": "s1", "index": 0}, {"type": "tool_use", "id": "t1", "index": 1}, {"type": "text", "text": " ", "index": 2}], tool_calls=[{"name": "edit_file", "args": {"path": "a.py"}, "id": "t1"}])
    system, told = to_claude([SystemMessage("너는 koda 다"), HumanMessage("고쳐줘"), gpt, ToolMessage("x = 1", tool_call_id="call_1", name="read_file"), own,
                              ToolMessage("", tool_call_id="t1", name="edit_file", status="error"), HumanMessage([{"type": "text", "text": "이 화면이야"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}])])
    assert system == [{"type": "text", "text": "너는 koda 다"}] and [m["role"] for m in told] == ["user", "assistant", "user", "assistant", "user"]
    assert told[1]["content"] == [{"type": "text", "text": "읽겠습니다."}, {"type": "tool_use", "id": "call_1", "name": "read_file", "input": {"path": "a.py"}}]          # of another model its words and calls alone
    assert told[3]["content"] == [{"type": "thinking", "thinking": "", "signature": "s1"}, {"type": "tool_use", "id": "t1", "name": "edit_file", "input": {"path": "a.py"}}]          # its own thought as it was, though there is nothing in it
    result, words, picture = told[4]["content"]
    assert result == {"type": "tool_result", "tool_use_id": "t1", "content": claude._EMPTY, "is_error": True} and words["text"] == "이 화면이야"
    assert picture["source"] == {"type": "base64", "media_type": "image/png", "data": "QUJD"}


def test_ids_and_blank_results_of_other_servers_are_put_right():
    # Kimi writes functions.read_file:0 and begins anew with every reply. Either would be refused, and with it every later request of the session.
    step = lambda text: [AIMessage("", tool_calls=[{"name": "read_file", "args": {}, "id": "functions.read_file:0"}]), ToolMessage(text, tool_call_id="functions.read_file:0", name="read_file")]
    _, told = to_claude([HumanMessage("읽어줘"), *step("x = 1"), *step(" \n")])
    ids = [b.get("id") or b.get("tool_use_id") for m in told[1:] for b in m["content"]]
    assert ids[0] == ids[1] != ids[2] == ids[3] and all(claude._NAME.search(i) is None for i in ids)
    assert told[-1]["content"][0]["content"] == claude._EMPTY


def test_the_name_of_a_model_leads_to_the_service_and_its_key_goes_nowhere_else():
    s = ModelSettings(_env_file=None, openai_model="claude-sonnet-5-6", anthropic_api_key="a", openai_api_key="o")
    model, provider, _ = build_model(s)
    assert (s.cloud, s.cloud_key, provider) == ("anthropic", "a", "openai") and isinstance(model, ClaudeChat) and coder_thinks(s, provider)
    assert (gpt := switch_model(s, "gpt-6-luna")).cloud_key == "o" and gpt.use_responses_api and switch_model(gpt, "claude-opus-5-6").cloud_key == "a"
    assert switch_model(s, "claude-opus-5-6", api_key="b").anthropic_api_key == "b"
    assert ModelSettings(_env_file=None, openai_model="claude-sonnet-5-6", openai_api_key="o").cloud_key == ""
    gateway = ModelSettings(_env_file=None, openai_model="claude-sonnet-5-6", openai_base_url="http://gateway/v1", openai_api_key="g", anthropic_api_key="a")
    assert gateway.cloud == "custom" and gateway.cloud_key == "g" and not isinstance(build_model(gateway)[0], ClaudeChat)       # it speaks as OpenAI does
    judge = _no_think(model, s)
    assert judge.reasoning_effort == "low" and judge.max_tokens >= 8192 and agent_model(model, s, provider, True).reasoning_effort == "medium"


def test_what_is_missing_is_said_at_the_start(monkeypatch):
    monkeypatch.setattr(claude, "find_spec", lambda name: None)
    assert "koda[tui,claude]" in claude.missing()


# --- through the package of the service, against a server that streams what the service streams ---

def event(kind, **data):
    return {"type": kind, **data}


def reply(*blocks, stop="end_turn", read=0):
    """blocks: ("think", signature), ("say", text before a call), ("text", words) or ("use", name, arguments as text, id)."""
    used = {"input_tokens": 40, "cache_read_input_tokens": read, "cache_creation_input_tokens": 60, "output_tokens": 1}
    out = [event("message_start", message={"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-6", "content": [], "stop_reason": None, "stop_sequence": None, "usage": used}), event("ping")]
    for i, (kind, *b) in enumerate(blocks):
        start, pieces = {
            "think": ({"type": "thinking", "thinking": "", "signature": ""}, [{"type": "signature_delta", "signature": b[0]}]),
            "say": ({"type": "thinking", "thinking": "", "signature": ""}, [{"type": "thinking_delta", "thinking": b[0]}, {"type": "signature_delta", "signature": "said"}]),
            "text": ({"type": "text", "text": ""}, [{"type": "text_delta", "text": b[0][:2]}, {"type": "text_delta", "text": b[0][2:]}]),
            "use": ({"type": "tool_use", "id": b[2] if len(b) > 2 else f"toolu_{i}", "name": b[0], "input": {}}, [{"type": "input_json_delta", "partial_json": p} for p in ("", b[1][:9], b[1][9:])] if len(b) > 1 else []),
        }[kind]
        out += [event("content_block_start", index=i, content_block=start), *(event("content_block_delta", index=i, delta=p) for p in pieces), event("content_block_stop", index=i)]
    return [*out, event("message_delta", delta={"stop_reason": stop, "stop_sequence": None}, usage={"output_tokens": 25, "output_tokens_details": {"thinking_tokens": 9}}), event("message_stop")]


def wrong(body) -> str:
    """What the service would refuse."""
    open_calls: set = set()
    for before, m in zip([None, *body["messages"]], body["messages"]):
        if before and before["role"] == m["role"] == "user":
            return "two messages of the user in a row"
        results = {b["tool_use_id"] for b in m["content"] if b["type"] == "tool_result"}
        if results != open_calls:
            return f"results {results} for calls {open_calls}"
        open_calls = {b["id"] for b in m["content"] if b["type"] == "tool_use"}
        if any(b["type"] == "text" and not b["text"].strip() for b in m["content"]):
            return "text content blocks must be non-empty"
    if {"temperature", "top_p"} & body.keys() or (body.get("tool_choice") or {}).get("type") in ("any", "tool"):
        return "sampling, or a tool that is forced"
    return ""


class Server:
    def __init__(self, replies, refuses=lambda body: ""):
        self.replies, self.bodies, self.asked, self.betas = list(replies), [], [], []
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def refuse(self, code, kind, why):
                data = json.dumps({"type": "error", "error": {"type": kind, "message": why}}).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if why := wrong(body) or refuses(body):
                    server.asked.append(why)
                    return self.refuse(400, "invalid_request_error", why)
                if body.get("output_config", {}).get("format"):          # the judges
                    server.asked.append(body)
                    fields = body["output_config"]["format"]["schema"]["properties"]
                    out = reply(("think", "j"), ("text", json.dumps({"work": True, "unseen": False} if "unseen" in fields else {"reasoning": "ok", "missing": "", "verdict": "pass"})))
                else:
                    server.bodies.append(body)
                    server.betas.append(self.headers.get("anthropic-beta") or "")
                    out = server.replies.pop(0)
                if isinstance(out, tuple):
                    return self.refuse(*out)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for e in out:
                    if e == "drop":
                        self.wfile.flush()
                        self.close_connection = True
                        return self.connection.close()
                    data = f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode()
                    self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_port}"


@pytest.fixture
def play(tmp_path, monkeypatch):
    pytest.importorskip("anthropic")
    servers = []
    monkeypatch.setattr(loop, "_WAITS_S", (0, 0, 0))
    monkeypatch.setitem(config._HOSTS, "127.0.0.1", "anthropic")
    monkeypatch.setattr(claude, "_lacks", {})
    monkeypatch.setattr("koda.llm._efforts", {})

    def go(*replies, refuses=lambda body: "", task="고쳐줘", transcript=None, **given):
        servers.append(server := Server(replies, refuses))
        settings = ModelSettings(_env_file=None, **{**dict(openai_model="claude-sonnet-5-6", openai_base_url=server.url, openai_api_key="k", structured_method="json_schema"), **given})
        model, provider, _ = build_model(settings)
        tokens, phases = [], []
        agent = Agent(agent_model(model, settings, provider, True), _no_think(model, settings), Workspace(tmp_path), lambda n, a: True, tokens.append, phases.append, transcript, log=ToolLog())

        async def run():
            try:
                return await asyncio.wait_for(agent.run(task), 20)
            finally:
                await claude.close_connections()
        turn, stop = asyncio.run(run())
        return server, {"answer": stop.answer, "verdict": turn.verdict, "said": "".join(tokens), "phases": phases, "entries": agent.loop.transcript.entries}

    yield go
    for s in servers:
        s.http.shutdown()
        s.http.server_close()


WRITE = json.dumps({"path": "a.py", "content": "LIMIT = 1000\n"})


def test_a_turn_from_the_request_to_the_verdict(play, tmp_path):
    server, out = play(reply(("think", "s1"), ("say", "파일을 만들겠습니다."), ("use", "write_file", WRITE), stop="tool_use"), reply(("say", "다 됐는지 봤습니다."), ("text", "만들었습니다."), read=100))
    first, second = server.bodies
    assert (tmp_path / "a.py").read_text() == "LIMIT = 1000\n" and out["verdict"] == "pass" and not [a for a in server.asked if isinstance(a, str)]
    assert out["answer"] == "만들었습니다." and out["said"] == "파일을 만들겠습니다.다 됐는지 봤습니다.\n\n만들었습니다."          # the screen begins a new paragraph at a call by itself
    assert first["thinking"]["display"] == "updates" and first["output_config"] == {"effort": "medium"} and all(b in server.betas[0] for b in claude._BETAS.values())
    assert first["cache_control"] and first["system"][-1]["cache_control"] and [bool(t.get("cache_control")) for t in first["tools"]].index(True) == len(first["tools"]) - 1 and all(t["eager_input_streaming"] and t["input_schema"]["type"] == "object" for t in first["tools"])
    assert second["messages"][:1] == first["messages"] and second["system"] == first["system"] and second["tools"] == first["tools"]        # or the thoughts would not fit any more, and the cache neither
    thought, said, call = second["messages"][1]["content"]
    assert thought == {"type": "thinking", "thinking": "", "signature": "s1"} and said == {"type": "thinking", "thinking": "파일을 만들겠습니다.", "signature": "said"}
    assert call["type"] == "tool_use" and call["input"]["path"] == "a.py"
    usage = [e.data["usage"] for e in out["entries"] if e.kind == "ai"][-1]
    assert usage["input_tokens"] == 200 and usage["input_token_details"]["cache_read"] == 100 and usage["output_token_details"]["reasoning"] == 9
    judge = next(a for a in server.asked if isinstance(a, dict))
    assert judge["output_config"]["effort"] == "low" and judge["max_tokens"] >= 8192 and "cache_control" not in judge and "tools" not in judge


@pytest.mark.parametrize("stop", ["max_tokens", "tool_use"])
def test_half_a_call_is_never_run(play, tmp_path, stop):
    server, out = play(reply(("use", "write_file", WRITE[:-8]), stop=stop), reply(("use", "write_file", WRITE), stop="tool_use"), reply(("text", "썼다")))
    assert out["answer"] == "썼다" and (tmp_path / "a.py").read_text() == "LIMIT = 1000\n"
    assert "잘려" in server.bodies[1]["messages"][-1]["content"][0]["content"][0]["text"]


def test_a_line_of_the_service_is_nobodys_word(play):
    from koda.transcript import BROKEN_OFF
    server, out = play(reply(("use", "write_file", WRITE), stop="tool_use"), reply(("say", BROKEN_OFF), stop="max_tokens"), reply(("say", "This part is done."), ("text", "만들었습니다.")))
    assert out["answer"] == "만들었습니다." and BROKEN_OFF not in out["said"] and "This part is done." in out["said"]


def test_a_gateway_that_speaks_as_the_service_does_gets_its_own_key():
    s = ModelSettings(_env_file=None, openai_model="claude-sonnet-5-6", anthropic_api_key="g", anthropic_base_url="https://claude.corp.example", openai_api_key="o")
    model, *_ = build_model(s)
    assert (s.cloud, s.cloud_key, model.openai_api_base) == ("anthropic", "g", "https://claude.corp.example")
    straight = switch_model(s, "claude-sonnet-5-6", base_url="https://api.anthropic.com")
    assert straight.cloud == "anthropic" and straight.cloud_key == ""          # it was given for the gateway
    assert switch_model(switch_model(s, "gpt-6-luna"), "claude-opus-5-6").openai_base_url == "https://claude.corp.example"


def test_a_service_that_is_overloaded_is_asked_again(play):
    late = [*reply(("text", "만들"))[:4], event("error", error={"type": "overloaded_error", "message": "Overloaded"})]
    server, out = play(reply(("use", "write_file", WRITE), stop="tool_use"), late, (529, "overloaded_error", "Overloaded"), reply(("text", "만들었습니다.")))
    assert out["answer"] == "만들었습니다." and len(server.bodies) == 4 and sum(p.startswith("retry:") for p in out["phases"]) == 2


def test_a_connection_that_breaks_repeats_that_reply_alone(play):
    server, out = play(reply(("use", "write_file", WRITE), stop="tool_use"), [*reply(("text", "거의 다"))[:5], "drop"], reply(("text", "만들었습니다.")))
    assert out["answer"] == "만들었습니다." and len(server.bodies) == 3 and server.bodies[1]["messages"] == server.bodies[2]["messages"]
    assert sum(e.kind == "tool" for e in out["entries"]) == 1


def test_a_model_of_before_is_asked_without_thinking(play):
    def refuses(body):
        if "thinking" in body:
            return "adaptive thinking is not supported on this model"
        return "output_config.effort: this model does not support the effort parameter" if (body.get("output_config") or {}).get("effort") else ""

    server, out = play(reply(("use", "write_file", WRITE), stop="tool_use"), reply(("text", "만들었습니다.")), refuses=refuses)
    assert out["answer"] == "만들었습니다." and out["verdict"] == "pass" and "output_config" not in server.bodies[0]
    assert sum(isinstance(a, str) for a in server.asked) == 3          # once for the thinking, and for the effort of the agent and that of the judge
    assert '"thinking"' not in json.dumps(server.bodies[1]["messages"])


def test_only_what_a_model_does_not_know_is_left_out(play):
    # A current one that lost the binding of its thoughts over the name of an effort would refuse every request after the first cut.
    refuses = lambda body: "output_config.effort: Input should be 'low', 'medium', 'high' or 'max'" if body["output_config"].get("effort") == "xhigh" else "thinking.display: Extra inputs are not permitted" if "display" in body["thinking"] else ""
    server, out = play(reply(("use", "write_file", WRITE), stop="tool_use"), reply(("text", "만들었습니다.")), refuses=refuses, reasoning_effort="xhigh")
    assert out["answer"] == "만들었습니다." and server.bodies[1]["output_config"]["effort"] == "max"
    assert server.bodies[1]["thinking"] == {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}} and server.betas[1] == claude._BETAS["block_binding"]
    server, out = play(reply(("use", "write_file", WRITE), stop="tool_use"), reply(("text", "만들었습니다.")), reasoning_effort="ultra")
    assert server.bodies[0]["output_config"]["effort"] == "medium"


def test_two_requests_at_once_learn_the_same(play, tmp_path):
    from langchain_core.messages import HumanMessage as Said
    refuses, model = (lambda body: "adaptive thinking is not supported" if "thinking" in body else ""), ClaudeChat(model_name="claude-haiku-4-5", openai_api_base="", openai_api_key="k", max_retries=0)
    both = Server([reply(("text", "하나")), reply(("text", "둘"))], refuses)
    model.openai_api_base = f"{both.url}/v1"         # the form koda's settings have for every other service

    async def ask():
        try:
            return await asyncio.gather(*(model.ainvoke([Said("뭐가 보여?")]) for _ in range(2)))
        finally:
            await claude.close_connections()
    try:
        assert sorted(r.text for r in asyncio.run(ask())) == ["둘", "하나"]
    finally:
        both.http.shutdown()
        both.http.server_close()


def test_a_reply_the_service_declines_says_so(play):
    server, out = play(reply(("use", "write_file", WRITE), stop="tool_use"), reply(stop="refusal"))
    assert "내용 필터" in out["answer"]


def test_a_conversation_goes_on_with_a_model_of_another_house(play):
    t = Transcript()
    t.user("읽어줘")
    t.ai(AIMessage([{"type": "reasoning", "id": "rs_1"}, {"type": "text", "text": "읽습니다", "index": 1, "id": "msg_9"}], tool_calls=[{"name": "read_file", "args": {"path": "b.py"}, "id": "call_9"}]))
    t.tool(ToolMessage("y = 2", tool_call_id="call_9", name="read_file"))
    t.ai(AIMessage("y 는 2 입니다"))
    t.end()
    server, out = play(reply(("think", "s1"), ("use", "write_file", WRITE), stop="tool_use"), reply(("text", "만들었습니다.")), transcript=t)
    assert out["answer"] == "만들었습니다." and server.bodies[0]["messages"][1]["content"][0] == {"type": "text", "text": "읽습니다"}
    from langchain_openai import ChatOpenAI
    for how in (True, False):           # and back: none of the parts the other service does not know
        sent = json.dumps(ChatOpenAI(model="gpt-6-luna", api_key="k", use_responses_api=how)._get_request_payload(t.view()), ensure_ascii=False)
        assert "signature" not in sent and '"tool_use"' not in sent and "만들었습니다." in sent

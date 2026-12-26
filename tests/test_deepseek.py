"""koda against a server that refuses what the documentation of DeepSeek says it refuses (api-docs.deepseek.com, read on 2026-12-27). It is the default provider, and one missed rule stops every request."""
from __future__ import annotations

import asyncio
import json
from urllib.parse import urlsplit

import pytest
from test_wire import Server, call, chunk, text

import koda.agent.loop as loop
import koda.config as config
from koda.agent.run import run_task
from koda.config import ModelSettings
from koda.session import Session
from koda.session_turn import SessionTurn
from koda.workspace import Workspace


def documented(body) -> str:
    """Why DeepSeek would answer 400, "" for a request it takes. What it ignores without a word counts as well."""
    thinks = body.get("reasoning_effort") != "none"
    if body["model"] not in ("deepseek-flash", "deepseek-v4-pro"):
        return "The supported API model names are deepseek-flash, deepseek-v4-pro"
    if (body.get("response_format") or {}).get("type") not in (None, "text", "json_object"):
        return "This response_format type is unavailable now"
    if body.get("reasoning_effort") not in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
        return "invalid reasoning effort"
    if "max_completion_tokens" in body or not 1 <= body.get("max_tokens", 0) <= 393_216:
        return "the limit of a reply is called max_tokens"
    if body.get("stream_options") and not body.get("stream"):
        return "stream_options needs stream"
    if thinks and body.get("tools"):
        if body.get("tool_choice") not in (None, "auto", "none"):
            return "tool_choice is not available in thinking mode"
        if any(m["role"] == "assistant" and "reasoning_content" not in m for m in body["messages"]):
            return "The `reasoning_content` in the thinking mode must be passed back to the API."
    return ""


def thinks(words):
    return chunk({"reasoning_content": words})


def uses(name, args, n, prompt):
    """A reply that thinks and makes one call, behind a prompt of that many tokens."""
    usage = {"prompt_tokens": prompt, "completion_tokens": 20, "total_tokens": prompt + 20, "prompt_cache_hit_tokens": prompt // 2, "prompt_tokens_details": {"cached_tokens": prompt // 2}}
    return [thinks(f"thought {n}"), *call(name, json.dumps(args), id=f"call_{n}"), chunk(finish="tool_calls", usage=usage)]


@pytest.fixture
def work(tmp_path, monkeypatch):
    """work(replies, *tasks[, refuses]) plays the requests in one session and returns (server, the results)."""
    servers = []
    monkeypatch.setattr(loop, "_WAITS_S", (0, 0, 0))

    def go(replies, *tasks, refuses=documented, **given):
        servers.append(server := Server(replies, refuses))
        host = urlsplit(server.url).hostname
        monkeypatch.setattr(config, "_DEEPSEEK", host)
        monkeypatch.setitem(config._HOSTS, host, "deepseek")
        settings = ModelSettings(_env_file=None, openai_base_url=server.url, deepseek_api_key="k", **given)
        session, out = Session(tmp_path), []
        for task in tasks:
            turn = SessionTurn(session, task)
            with session.working():
                out.append(asyncio.run(asyncio.wait_for(run_task(task, Workspace(tmp_path), lambda name, args: True, lambda t: None, lambda p: None, session=session, settings=settings, mcp_tools=[], tool_log=turn.log), 30)))
                turn.finish(out[-1])
        return server, out, session

    yield go
    for s in servers:
        s.http.shutdown()
        s.http.server_close()


def test_a_long_conversation_breaks_no_rule(work, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "big.txt").write_text("".join(f"{i} the loader reads a value from the file and keeps it\n" for i in range(1500)))
    replies = [uses("edit_file", {"path": "a.py", "old": "x = 1", "new": "x = 2"}, 1, 3000), [thinks("done"), *text("고쳤습니다.")]]
    replies += [uses("run_command", {"command": f"cat big.txt # {i}"}, i, 2500 * i) for i in range(2, 13)] + [[thinks("done"), *text("다 읽었습니다.")]] * 12
    server, (first, second), session = work(replies, "x 를 2 로 바꿔줘", "big.txt 를 여러 번 읽어봐", context_budget_tokens=32_000)
    assert not server.refused and first["verdict"] == "pass" and second["final"] == "다 읽었습니다."
    assert session.transcript.last("record") and {b["model"] for b in server.bodies} == {"deepseek-flash"}          # the front was cut on the way
    assert all(b["reasoning_effort"] != "none" for b in server.bodies)         # the agent thinks
    sent = [m for m in server.bodies[1]["messages"] if m["role"] == "assistant"]
    assert sent[0]["reasoning_content"] == "thought 1"


@pytest.mark.parametrize("said", ["The `reasoning_content` in the thinking mode must be passed back to the API.", "tool_choice is not available in thinking mode"])
def test_where_thinking_is_refused_after_all_the_work_goes_on_without(work, tmp_path, said):
    (tmp_path / "a.py").write_text("x = 1\n")
    refuses = lambda body: said if body.get("tools") and body.get("stream") and body["reasoning_effort"] != "none" else documented(body)
    server, (out,), _ = work([uses("edit_file", {"path": "a.py", "old": "x = 1", "new": "x = 2"}, 1, 3000), text("고쳤습니다.")], "x 를 2 로 바꿔줘", refuses=refuses)
    assert out["final"] == "고쳤습니다." and server.refused == [said] and (tmp_path / "a.py").read_text() == "x = 2\n"
